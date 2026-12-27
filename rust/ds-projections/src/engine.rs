//! `ProjectionEngine`: `run_cycle` (due retries, then new events past the cursor), the retry
//! queue and dead letter, and `rebuild`.
//!
//! Quirks of the Python engine that are kept on purpose:
//! - the cursor is the *timestamp* of the last event applied, and the next fetch is
//!   `event_timestamp > cursor`, so an event sharing that timestamp is not fetched again;
//! - a failed event does not stop the batch, and the cursor only moves to the next success;
//! - a retry that succeeds moves the cursor to the retried event, even if that is older;
//! - the retry insert is `ON CONFLICT DO NOTHING` on a table with no unique key, so it never
//!   conflicts.

use rusqlite::{params, Connection, OptionalExtension};
use serde_json::Value;

use crate::event::row_to_event;
use crate::registry::Projection;
use crate::time::Instant;
use crate::{EngineError, Result};

/// The summary of one projection's run. `duration_ms` is not carried.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProjectionResult {
    pub projection_name: String,
    pub events_processed: i64,
    pub rows_written: i64,
    pub errors: Vec<String>,
}

pub struct Engine<'c> {
    conn: &'c Connection,
    projections: Vec<Projection>,
}

fn table_for(source: &str) -> &'static str {
    match source {
        "business" => "business_canonical_events",
        _ => "ai_canonical_events",
    }
}

fn cursor_col(source: &str) -> &'static str {
    match source {
        "business" => "last_processed_business_event_id",
        _ => "last_processed_ai_event_id",
    }
}

/// `_build_type_filter`: `LIKE` for a pattern with `%`, `=` otherwise.
fn type_filter(types: &[&str]) -> String {
    let clauses: Vec<&str> = types
        .iter()
        .map(|t| {
            if t.contains('%') {
                "event_type LIKE ?"
            } else {
                "event_type = ?"
            }
        })
        .collect();
    format!("({})", clauses.join(" OR "))
}

/// What `str(exc)` gives for the failure.
fn message(err: &ds_authority::AuthorityError) -> String {
    match err {
        ds_authority::AuthorityError::Sqlite(e) => e.to_string(),
        other => other.to_string(),
    }
}

impl<'c> Engine<'c> {
    /// Register `projections` (an `INSERT OR IGNORE` of each one's `projection_state` row).
    pub fn new(conn: &'c Connection, projections: Vec<Projection>) -> Result<Self> {
        for p in &projections {
            conn.execute(
                "INSERT OR IGNORE INTO projection_state (projection_name) VALUES (?)",
                [p.name],
            )?;
        }
        Ok(Engine { conn, projections })
    }

    pub fn projections(&self) -> &[Projection] {
        &self.projections
    }

    /// One processing cycle: due retries first, then new events, for one projection or all.
    pub fn run_cycle(&self, name: Option<&str>) -> Result<Vec<ProjectionResult>> {
        self.run_cycle_at(name, Instant::now())
    }

    pub fn run_cycle_at(&self, name: Option<&str>, now: Instant) -> Result<Vec<ProjectionResult>> {
        let targets: Vec<&Projection> = match name {
            Some(n) if self.projections.iter().any(|p| p.name == n) => {
                self.projections.iter().filter(|p| p.name == n).collect()
            }
            _ => self.projections.iter().collect(),
        };
        let mut results = Vec::new();
        for proj in targets {
            self.process_retries(proj, now)?;
            results.push(self.apply_v2(proj, now)?);
        }
        Ok(results)
    }

    /// `proj.handle` in its own transaction: committed on success, rolled back on failure.
    fn handle(
        &self,
        proj: &Projection,
        event: &Value,
        now: &str,
    ) -> std::result::Result<usize, String> {
        let tx = self
            .conn
            .unchecked_transaction()
            .map_err(|e| e.to_string())?;
        match (proj.handle)(&tx, event, now) {
            Ok(n) => {
                tx.commit().map_err(|e| e.to_string())?;
                Ok(n)
            }
            Err(e) => Err(message(&e)),
        }
    }

    fn read_events(
        &self,
        table: &str,
        source: &str,
        types: &[&str],
        after: Option<&str>,
    ) -> Result<Vec<Value>> {
        let time_clause = if after.is_some() {
            "event_timestamp > ? AND "
        } else {
            ""
        };
        let sql = format!(
            "SELECT * FROM {table} WHERE {time_clause}{} ORDER BY event_timestamp ASC",
            type_filter(types)
        );
        let mut stmt = self.conn.prepare(&sql)?;
        let mut params: Vec<&dyn rusqlite::ToSql> = Vec::new();
        if let Some(a) = &after {
            params.push(a);
        }
        for t in types {
            params.push(t);
        }
        let mut rows = stmt.query(params.as_slice())?;
        let mut out = Vec::new();
        while let Some(row) = rows.next()? {
            out.push(row_to_event(row, source)?);
        }
        Ok(out)
    }

    fn apply_v2(&self, proj: &Projection, now: Instant) -> Result<ProjectionResult> {
        let (mut events_processed, mut rows_written) = (0i64, 0i64);
        let mut errors = Vec::new();
        let now_s = now.isoformat();
        for source in proj.source.sources() {
            let table = table_for(source);
            let col = cursor_col(source);
            let last_ts = self.cursor_timestamp(proj.name, col, table)?;
            let events =
                self.read_events(table, source, proj.consumed_event_types, Some(&last_ts))?;
            for event in events {
                let event_id = event["event_id"].as_str().unwrap_or_default().to_string();
                match self.handle(proj, &event, &now_s) {
                    Ok(written) => {
                        rows_written += written as i64;
                        events_processed += 1;
                        self.advance_cursor(proj.name, col, &event_id, &now_s)?;
                        self.update_metrics(proj.name, 1, 0)?;
                    }
                    Err(err) => {
                        errors.push(format!("{event_id}: {err}"));
                        self.schedule_retry(proj, &event_id, source, &err, now)?;
                        self.update_metrics(proj.name, 0, 1)?;
                    }
                }
            }
        }
        Ok(ProjectionResult {
            projection_name: proj.name.to_string(),
            events_processed,
            rows_written,
            errors,
        })
    }

    /// The timestamp of the event the cursor names, or the epoch.
    fn cursor_timestamp(&self, name: &str, col: &str, table: &str) -> Result<String> {
        const EPOCH: &str = "1970-01-01T00:00:00+00:00";
        let last: Option<Option<String>> = self
            .conn
            .query_row(
                &format!("SELECT {col} FROM projection_state WHERE projection_name = ?"),
                [name],
                |r| r.get(0),
            )
            .optional()?;
        let Some(last_id) = last.flatten().filter(|s| !s.is_empty()) else {
            return Ok(EPOCH.into());
        };
        let ts: Option<String> = self
            .conn
            .query_row(
                &format!("SELECT event_timestamp FROM {table} WHERE event_id = ?"),
                [&last_id],
                |r| r.get(0),
            )
            .optional()?;
        Ok(ts.unwrap_or_else(|| EPOCH.into()))
    }

    fn advance_cursor(&self, name: &str, col: &str, event_id: &str, now: &str) -> Result<()> {
        self.conn.execute(
            &format!(
                "UPDATE projection_state SET {col} = ?, last_run_at = ? WHERE projection_name = ?"
            ),
            params![event_id, now, name],
        )?;
        Ok(())
    }

    fn update_metrics(&self, name: &str, processed: i64, failed: i64) -> Result<()> {
        self.conn.execute(
            "UPDATE projection_state SET events_processed_total = events_processed_total + ?, \
             events_failed_total = events_failed_total + ? WHERE projection_name = ?",
            params![processed, failed, name],
        )?;
        Ok(())
    }

    fn schedule_retry(
        &self,
        proj: &Projection,
        event_id: &str,
        source: &str,
        error: &str,
        now: Instant,
    ) -> Result<()> {
        let current: i64 = self
            .conn
            .query_row(
                "SELECT retry_count FROM projection_retry_queue \
                 WHERE event_id = ? AND projection_name = ? ORDER BY id DESC LIMIT 1",
                params![event_id, proj.name],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or(0);
        let next_attempt = current + 1;
        if next_attempt > proj.retry_policy.max_retries {
            self.dead_letter(proj.name, event_id, source, error, current, now)?;
            self.conn.execute(
                "DELETE FROM projection_retry_queue WHERE event_id = ? AND projection_name = ?",
                params![event_id, proj.name],
            )?;
        } else {
            let next_at = proj.retry_policy.next_retry_at(now, current);
            self.conn.execute(
                "INSERT INTO projection_retry_queue \
                 (event_id, event_source, projection_name, next_retry_at, retry_count) \
                 VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                params![event_id, source, proj.name, next_at, next_attempt],
            )?;
        }
        Ok(())
    }

    /// One row per stuck event: the newest failure replaces an active row, a settled one is
    /// never revived (issue #719 in the Python source).
    fn dead_letter(
        &self,
        name: &str,
        event_id: &str,
        source: &str,
        error: &str,
        retry_count: i64,
        now: Instant,
    ) -> Result<()> {
        let now = now.isoformat();
        // The Python traceback has no counterpart here; the column carries the message again.
        let trace = error;
        let updated = self.conn.execute(
            "UPDATE projection_dead_letter SET error_message = ?, error_traceback = ?, \
             failed_at = ?, retry_count = ?, last_retry_at = ? \
             WHERE event_id = ? AND projection_name = ? AND status = 'active'",
            params![error, trace, now, retry_count, now, event_id, name],
        )?;
        if updated == 0 {
            self.conn.execute(
                "INSERT INTO projection_dead_letter (event_id, event_source, projection_name, \
                 error_message, error_traceback, failed_at, retry_count, last_retry_at, status) \
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')",
                params![event_id, source, name, error, trace, now, retry_count, now],
            )?;
        }
        Ok(())
    }

    fn process_retries(&self, proj: &Projection, now: Instant) -> Result<()> {
        let now_s = now.isoformat();
        let due: Vec<(i64, String, String, i64)> = {
            let mut stmt = self.conn.prepare(
                "SELECT id, event_id, event_source, retry_count FROM projection_retry_queue \
                 WHERE projection_name = ? AND next_retry_at <= ? ORDER BY next_retry_at ASC",
            )?;
            let rows = stmt.query_map(params![proj.name, now_s], |r| {
                Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))
            })?;
            rows.collect::<rusqlite::Result<_>>()?
        };
        for (retry_id, event_id, source, retry_count) in due {
            let table = table_for(&source);
            let event = {
                let mut stmt = self
                    .conn
                    .prepare(&format!("SELECT * FROM {table} WHERE event_id = ?"))?;
                let mut rows = stmt.query([&event_id])?;
                match rows.next()? {
                    Some(row) => Some(row_to_event(row, &source)?),
                    None => None,
                }
            };
            let Some(event) = event else {
                self.conn.execute(
                    "DELETE FROM projection_retry_queue WHERE id = ?",
                    [retry_id],
                )?;
                continue;
            };
            match self.handle(proj, &event, &now_s) {
                Ok(_) => {
                    self.conn.execute(
                        "DELETE FROM projection_retry_queue WHERE id = ?",
                        [retry_id],
                    )?;
                    self.advance_cursor(proj.name, cursor_col(&source), &event_id, &now_s)?;
                }
                Err(err) => {
                    let next_attempt = retry_count + 1;
                    if next_attempt > proj.retry_policy.max_retries {
                        self.dead_letter(proj.name, &event_id, &source, &err, retry_count, now)?;
                        self.conn.execute(
                            "DELETE FROM projection_retry_queue WHERE id = ?",
                            [retry_id],
                        )?;
                    } else {
                        let next_at = proj.retry_policy.next_retry_at(now, next_attempt);
                        self.conn.execute(
                            "UPDATE projection_retry_queue SET retry_count = ?, next_retry_at = ? \
                             WHERE id = ?",
                            params![next_attempt, next_at, retry_id],
                        )?;
                    }
                }
            }
        }
        Ok(())
    }

    /// Clear the target tables (foreign keys off, so child tables do not block the delete) and
    /// replay every matching event in timestamp order, without retries.
    pub fn rebuild(&self, name: &str) -> Result<ProjectionResult> {
        self.rebuild_at(name, Instant::now())
    }

    pub fn rebuild_at(&self, name: &str, now: Instant) -> Result<ProjectionResult> {
        let proj = self
            .projections
            .iter()
            .find(|p| p.name == name)
            .ok_or_else(|| EngineError::NotRegistered(name.to_string()))?;
        let now_s = now.isoformat();
        let (mut events_processed, mut rows_written) = (0i64, 0i64);
        let mut errors = Vec::new();

        let fk: i64 = self
            .conn
            .query_row("PRAGMA foreign_keys", [], |r| r.get(0))?;
        self.conn.pragma_update(None, "foreign_keys", "OFF")?;
        for table in proj.target_tables {
            // A table that does not exist is skipped, as Python's OperationalError handler does.
            let _ = self.conn.execute(&format!("DELETE FROM {table}"), []);
        }
        self.conn
            .pragma_update(None, "foreign_keys", if fk != 0 { "ON" } else { "OFF" })?;

        for source in proj.source.sources() {
            let events =
                self.read_events(table_for(source), source, proj.consumed_event_types, None)?;
            let mut last: Option<String> = None;
            for event in events {
                let event_id = event["event_id"].as_str().unwrap_or_default().to_string();
                match self.handle(proj, &event, &now_s) {
                    Ok(written) => {
                        rows_written += written as i64;
                        events_processed += 1;
                        last = Some(event_id);
                    }
                    Err(err) => errors.push(format!("{event_id}: {err}")),
                }
            }
            if let Some(id) = last {
                self.advance_cursor(proj.name, cursor_col(source), &id, &now_s)?;
            }
        }
        Ok(ProjectionResult {
            projection_name: proj.name.to_string(),
            events_processed,
            rows_written,
            errors,
        })
    }

    pub fn rebuild_all(&self) -> Result<Vec<ProjectionResult>> {
        self.projections
            .iter()
            .map(|p| self.rebuild(p.name))
            .collect()
    }
}
