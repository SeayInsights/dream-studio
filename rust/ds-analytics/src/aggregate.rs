//! `run_aggregation` of `core/analytics/aggregate_metrics.py`: the rollup tables of the analytics
//! store, rebuilt from `studio.db`.
//!
//! Each rollup is its own step. A step that fails is reported in the summary as `error: <message>`
//! and the others still run, as in Python. Rows are written one statement at a time, each in its
//! own transaction, so a row that violates a constraint leaves the rows before it written
//! (DuckDB's `executemany` does the same).

use std::path::Path;

use duckdb::types::Value as Duck;
use duckdb::Connection;
use rusqlite::types::Value as Lite;
use serde_json::{json, Map, Value};

use crate::{ddl, ensure_native_duckdb, ensure_schema, Error, Result};

/// The message of an error without this crate's prefix, as Python's `str(e)` would give it.
fn message(e: &Error) -> String {
    match e {
        Error::Duck(e) => e.to_string(),
        Error::Sqlite(e) => e.to_string(),
        other => other.to_string(),
    }
}

fn duck(v: Lite) -> Duck {
    match v {
        Lite::Null => Duck::Null,
        Lite::Integer(i) => Duck::BigInt(i),
        Lite::Real(f) => Duck::Double(f),
        Lite::Text(s) => Duck::Text(s),
        Lite::Blob(b) => Duck::Blob(b),
    }
}

/// Run `sql` on the source and return every row as DuckDB values.
fn rows(src: &rusqlite::Connection, sql: &str, width: usize) -> Result<Vec<Vec<Lite>>> {
    let mut stmt = src.prepare(sql)?;
    let mut out = Vec::new();
    let mut it = stmt.query([])?;
    while let Some(row) = it.next()? {
        out.push(
            (0..width)
                .map(|i| row.get::<_, Lite>(i))
                .collect::<std::result::Result<_, _>>()?,
        );
    }
    Ok(out)
}

/// `INSERT OR REPLACE`, one row per statement.
fn write(agg: &Connection, sql: &str, rows: Vec<Vec<Duck>>) -> Result<()> {
    for row in rows {
        agg.execute(sql, duckdb::params_from_iter(row))?;
    }
    Ok(())
}

fn int(v: &Lite) -> Option<i64> {
    match v {
        Lite::Integer(i) => Some(*i),
        _ => None,
    }
}

/// Python's `str()` of a value, as an f-string would interpolate it.
fn py_str(v: &Lite) -> String {
    match v {
        Lite::Null => "None".into(),
        Lite::Integer(i) => i.to_string(),
        Lite::Real(f) => f.to_string(),
        Lite::Text(s) => s.clone(),
        Lite::Blob(_) => String::new(),
    }
}

fn finding_rollups(src: &rusqlite::Connection, agg: &Connection, now: &str) -> Result<usize> {
    let sql = format!(
        "SELECT project_id, 'unknown' AS skill_id, COALESCE(severity, 'unknown') AS severity,
                date(created_at) AS day, COUNT(*) AS finding_count, 0 AS new_count,
                SUM(CASE WHEN current_status IN ('resolved','fixed') THEN 1 ELSE 0 END) AS fixed_count,
                SUM(CASE WHEN current_status = 'open' THEN 1 ELSE 0 END) AS persisting_count
         FROM ({})
         WHERE project_id IS NOT NULL
         GROUP BY project_id, severity, day",
        ddl()["findings_current_status_sql"]
            .as_str()
            .expect("findings_current_status_sql")
    );
    let found = rows(src, &sql, 8)?;
    let n = found.len();
    let out = found
        .into_iter()
        .map(|r| {
            let mut v: Vec<Duck> = r.into_iter().map(duck).collect();
            v.push(Duck::Text(now.into()));
            v
        })
        .collect();
    write(
        agg,
        "INSERT OR REPLACE INTO finding_rollups
         (project_id, skill_id, severity, day, finding_count,
          new_count, fixed_count, persisting_count, updated_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        out,
    )?;
    Ok(n)
}

fn rule_fire_rates(src: &rusqlite::Connection, agg: &Connection, now: &str) -> Result<usize> {
    let found = rows(
        src,
        "SELECT COALESCE(vuln_class, 'unknown') AS rule_id, 'unknown' AS skill_id,
                COUNT(*) AS fire_count, MAX(created_at) AS last_fired_at
         FROM security_events
         WHERE event_kind = 'finding.recorded' AND vuln_class IS NOT NULL
         GROUP BY vuln_class",
        4,
    )?;
    let n = found.len();
    let out = found
        .into_iter()
        .map(|r| {
            let mut c = r.into_iter();
            let (rule, skill, fires, last) = (c.next(), c.next(), c.next(), c.next());
            // dismiss_count is 0 and fp_rate NULL: guard_events was dropped in migration 133.
            vec![
                duck(rule.unwrap()),
                duck(skill.unwrap()),
                duck(fires.unwrap()),
                Duck::BigInt(0),
                Duck::Null,
                duck(last.unwrap()),
                Duck::Text(now.into()),
            ]
        })
        .collect();
    write(
        agg,
        "INSERT OR REPLACE INTO rule_fire_rates
         (rule_id, skill_id, fire_count, dismiss_count, fp_rate, last_fired_at, updated_at)
         VALUES (?, ?, ?, ?, ?, ?, ?)",
        out,
    )?;
    Ok(n)
}

fn baseline_trends(src: &rusqlite::Connection, agg: &Connection, now: &str) -> Result<usize> {
    let found = rows(
        src,
        "SELECT sr.project_id, COALESCE(sr.skill_id, 'unknown') AS skill_id,
                SUM(CASE WHEN sr.is_baseline = 1 THEN sr.findings_count ELSE 0 END) AS baseline_count,
                SUM(CASE WHEN sr.is_baseline = 0 THEN sr.findings_count ELSE 0 END) AS current_count,
                COUNT(sr.scan_id) AS scan_count, MAX(sr.started_at) AS last_scan_at
         FROM scan_runs sr
         WHERE sr.project_id IS NOT NULL AND sr.status = 'completed'
         GROUP BY sr.project_id, sr.skill_id",
        6,
    )?;
    let n = found.len();
    let mut out = Vec::new();
    for r in found {
        let (Some(base), Some(cur)) = (int(&r[2]), int(&r[3])) else {
            return Err(Error::Format("a scan count is not an integer".into()));
        };
        let trend = if cur < base {
            "improving"
        } else if cur == base {
            "stable"
        } else {
            "regressing"
        };
        out.push(vec![
            duck(r[0].clone()),
            duck(r[1].clone()),
            Duck::BigInt(base),
            Duck::BigInt(cur),
            Duck::BigInt(cur - base),
            Duck::Text(trend.into()),
            duck(r[4].clone()),
            duck(r[5].clone()),
            Duck::Text(now.into()),
        ]);
    }
    write(
        agg,
        "INSERT OR REPLACE INTO baseline_trends
         (project_id, skill_id, baseline_count, current_count, delta,
          trend_direction, scan_count, last_scan_at, updated_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        out,
    )?;
    Ok(n)
}

fn pattern_catalog(src: &rusqlite::Connection, agg: &Connection, now: &str) -> Result<usize> {
    let found = rows(
        src,
        "SELECT project_id, skill_id, COUNT(*) AS occurrence_count,
                AVG(findings_count) AS avg_findings_per_run, MAX(started_at) AS last_seen_at
         FROM scan_runs
         WHERE project_id IS NOT NULL AND status = 'completed'
         GROUP BY project_id, skill_id
         HAVING occurrence_count >= 2",
        5,
    )?;
    let n = found.len();
    let out = found
        .into_iter()
        .map(|r| {
            let id = format!(
                "{:x}",
                md5::compute(format!("{}:{}", py_str(&r[0]), py_str(&r[1])))
            );
            vec![
                Duck::Text(id),
                duck(r[0].clone()),
                duck(r[1].clone()),
                duck(r[2].clone()),
                duck(r[3].clone()),
                duck(r[4].clone()),
                Duck::Text(now.into()),
            ]
        })
        .collect();
    write(
        agg,
        "INSERT OR REPLACE INTO pattern_catalog
         (pattern_id, project_id, skill_sequence, occurrence_count,
          avg_findings_per_run, last_seen_at, updated_at)
         VALUES (?, ?, ?, ?, ?, ?, ?)",
        out,
    )?;
    Ok(n)
}

fn step(summary: &mut Map<String, Value>, name: &str, result: Result<usize>) {
    summary.insert(
        name.into(),
        match result {
            Ok(n) => json!(n),
            Err(e) => json!(format!("error: {}", message(&e))),
        },
    );
}

/// Rebuild the rollup tables of the store at `analytics_db` from `studio_db`.
///
/// `state_dir` is only the label written to `_aggregate_meta` (`source_db`): Python builds it from
/// its ambient state directory, whatever store it was asked to write. `now` is the stamp for
/// every row, an ISO-8601 UTC time. Returns Python's summary document.
pub fn run_aggregation(
    analytics_db: &Path,
    studio_db: &Path,
    state_dir: &Path,
    now: &str,
) -> Result<Value> {
    ensure_native_duckdb(analytics_db)?;
    if let Some(parent) = analytics_db.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let agg = Connection::open(analytics_db)?;
    ensure_schema(&agg)?;

    let src = match rusqlite::Connection::open_with_flags(
        studio_db,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    ) {
        Ok(c) => c,
        Err(e) => {
            // rusqlite appends the path to "unable to open database file"; sqlite3 does not.
            let shown = e.to_string();
            let shown = shown
                .strip_suffix(&format!(": {}", studio_db.display()))
                .unwrap_or(&shown);
            return Ok(json!({
                "error": format!("Could not connect to studio.db: {shown}"),
                "tables_written": {},
            }));
        }
    };

    let mut summary = Map::new();
    step(
        &mut summary,
        "finding_rollups",
        finding_rollups(&src, &agg, now),
    );
    step(
        &mut summary,
        "rule_fire_rates",
        rule_fire_rates(&src, &agg, now),
    );
    step(
        &mut summary,
        "baseline_trends",
        baseline_trends(&src, &agg, now),
    );
    // guard_events was dropped in migration 133, so there is nothing to calibrate from.
    summary.insert("guard_calibration".into(), json!(0));
    step(
        &mut summary,
        "pattern_catalog",
        pattern_catalog(&src, &agg, now),
    );
    // No tracking data exists yet: the table is left empty.
    summary.insert("recommendation_outcomes".into(), json!(0));

    for (key, value) in [
        ("last_aggregated_at", now.to_string()),
        (
            "source_db",
            state_dir.join("studio.db").to_string_lossy().into_owned(),
        ),
    ] {
        agg.execute(
            "INSERT OR REPLACE INTO _aggregate_meta (key, value) VALUES (?, ?)",
            duckdb::params![key, value],
        )?;
    }

    Ok(json!({"status": "ok", "tables_written": summary, "timestamp": now}))
}
