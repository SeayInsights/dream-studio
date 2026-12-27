//! Port of `spool.ingestor._write_to_dual_canonical`: route an event envelope to
//! `business_canonical_events`, `ai_canonical_events`, both, or neither, idempotently.
//!
//! Like the Python, it creates the two tables and their indexes if they are missing (a spool
//! target that has never been migrated), heals an `ai_canonical_events` that predates
//! migration 156 by adding `project_id`, and uses `INSERT OR IGNORE` on the `event_id`
//! primary key so replaying an event is a no-op.
//!
//! Not ported: the `EventValidator` gate in `EventStore.write_event` (validate, log the
//! failure, emit `event.validation.failed`). This is the layer below it, the one the spool
//! ingestor calls.

use std::path::Path;
use std::time::Duration;

use rusqlite::types::Value as SqlValue;
use rusqlite::{params_from_iter, Connection};
use serde_json::Value;

use crate::correlation::{extract_correlation_ids, object_or_empty};
use crate::error::{EventsError, Result};
use crate::pyjson;
use crate::routes::{get_routes, is_registered};

const CREATE_BUSINESS: &str = r#"
                CREATE TABLE IF NOT EXISTS business_canonical_events (
                    event_id TEXT PRIMARY KEY,
                    received_at TEXT NOT NULL DEFAULT (datetime('now', 'utc')),
                    event_type TEXT NOT NULL,
                    event_timestamp TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    trace JSON NOT NULL DEFAULT '{}',
                    payload JSON NOT NULL DEFAULT '{}',
                    correlation_id TEXT,
                    project_id TEXT,
                    milestone_id TEXT,
                    work_order_id TEXT,
                    task_id TEXT,
                    severity TEXT NOT NULL DEFAULT 'info',
                    source TEXT NOT NULL DEFAULT 'ingestor'
                )
            "#;

const CREATE_AI: &str = r#"
                CREATE TABLE IF NOT EXISTS ai_canonical_events (
                    event_id TEXT PRIMARY KEY,
                    received_at TEXT NOT NULL DEFAULT (datetime('now', 'utc')),
                    event_type TEXT NOT NULL,
                    event_timestamp TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    trace JSON NOT NULL DEFAULT '{}',
                    payload JSON NOT NULL DEFAULT '{}',
                    correlation_id TEXT,
                    session_id TEXT,
                    skill_id TEXT,
                    workflow_id TEXT,
                    agent_id TEXT,
                    hook_id TEXT,
                    model_id TEXT,
                    severity TEXT NOT NULL DEFAULT 'info',
                    source TEXT NOT NULL DEFAULT 'ingestor',
                    -- Migration 156. Declared here too because this CREATE runs
                    -- against any DB that has not been migrated (tests, fresh
                    -- spool targets); without it the INSERT below fails with
                    -- "no column named project_id" and every event is dropped.
                    project_id TEXT
                )
            "#;

const BUSINESS_INDEXES: [&str; 3] = [
    "CREATE INDEX IF NOT EXISTS idx_bce_correlation_id ON business_canonical_events(correlation_id)",
    "CREATE INDEX IF NOT EXISTS idx_bce_event_type ON business_canonical_events(event_type)",
    "CREATE INDEX IF NOT EXISTS idx_bce_project_id ON business_canonical_events(project_id)",
];

const AI_INDEXES: [&str; 3] = [
    "CREATE INDEX IF NOT EXISTS idx_ace_correlation_id ON ai_canonical_events(correlation_id)",
    "CREATE INDEX IF NOT EXISTS idx_ace_event_type ON ai_canonical_events(event_type)",
    "CREATE INDEX IF NOT EXISTS idx_ace_session_id ON ai_canonical_events(session_id)",
];

/// What `write_dual_canonical` did, for the caller and for tests.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct WriteOutcome {
    /// Rows newly inserted into `business_canonical_events`.
    pub business_inserted: usize,
    /// Rows newly inserted into `ai_canonical_events`.
    pub ai_inserted: usize,
    /// The event type routes nowhere: raw only.
    pub raw_only: bool,
}

/// Python truthiness of a JSON value: `None`, `""`, `0`, `False`, `[]`, `{}` are falsy.
fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// Bind a JSON value the way Python's `sqlite3` binds the equivalent object.
pub fn bind(v: &Value) -> Result<SqlValue> {
    Ok(match v {
        Value::Null => SqlValue::Null,
        Value::Bool(b) => SqlValue::Integer(i64::from(*b)),
        Value::Number(n) => match n.as_i64() {
            Some(i) => SqlValue::Integer(i),
            None => SqlValue::Real(n.as_f64().unwrap_or(f64::NAN)),
        },
        Value::String(s) => SqlValue::Text(s.clone()),
        Value::Array(_) => return Err(EventsError::Unbindable("list")),
        Value::Object(_) => return Err(EventsError::Unbindable("dict")),
    })
}

fn opt(v: &Option<Value>) -> Result<SqlValue> {
    v.as_ref().map(bind).unwrap_or(Ok(SqlValue::Null))
}

/// `datetime.now(UTC).isoformat()`: `2026-12-27T17:48:19.123456+00:00`, with the fraction
/// left off when it is exactly zero, as Python does.
pub fn utc_isoformat_now() -> String {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default();
    isoformat(now.as_secs() as i64, now.subsec_micros())
}

pub(crate) fn isoformat(secs: i64, micros: u32) -> String {
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    // Civil-from-days (Howard Hinnant), proleptic Gregorian.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    let frac = if micros == 0 {
        String::new()
    } else {
        format!(".{micros:06}")
    };
    format!(
        "{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}{frac}+00:00",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    )
}

fn required<'a>(envelope: &'a Value, key: &'static str) -> Result<&'a Value> {
    envelope.get(key).ok_or(EventsError::MissingField(key))
}

/// An envelope key with a default when it is absent (present-but-null stays null, as in
/// Python's `dict.get(key, default)`).
fn get_or(envelope: &Value, key: &str, default: Value) -> Value {
    envelope.get(key).cloned().unwrap_or(default)
}

/// Write one envelope to the canonical tables its event type routes to.
pub fn write_dual_canonical(envelope: &Value, db_path: &Path) -> Result<WriteOutcome> {
    write_dual_canonical_at(envelope, db_path, &utc_isoformat_now())
}

/// As `write_dual_canonical`, with the `received_at` stamp given (tests pin it).
pub fn write_dual_canonical_at(
    envelope: &Value,
    db_path: &Path,
    received_at: &str,
) -> Result<WriteOutcome> {
    // `envelope.get("event_type", "")`: an absent key is "", a present null stays NULL (and the
    // NOT NULL column makes the INSERT OR IGNORE skip the row, as in Python), and a number is
    // stored as the text SQLite's affinity makes of it. Anything that is not a string is not in
    // the registry, so it routes by the default.
    let event_type_value = envelope
        .get("event_type")
        .cloned()
        .unwrap_or_else(|| Value::String(String::new()));
    let event_type = event_type_value.as_str().unwrap_or("");
    let routes = get_routes(event_type);
    let event_type_sql = bind(&event_type_value)?;

    if !is_registered(event_type) {
        eprintln!(
            "[ds-ingestor] WARNING: event_type {event_type:?} not in registry \
             — defaulting to dual canonical write (event_id={:?})",
            envelope.get("event_id").and_then(Value::as_str)
        );
    }

    if routes.is_raw_only() {
        return Ok(WriteOutcome {
            business_inserted: 0,
            ai_inserted: 0,
            raw_only: true,
        });
    }

    let ids = extract_correlation_ids(envelope)?;
    let trace = Value::Object(object_or_empty(envelope.get("trace")));
    let trace_text = pyjson::dumps(&trace);
    let payload_text = pyjson::dumps(&get_or(
        envelope,
        "payload",
        Value::Object(Default::default()),
    ));
    let event_id = bind(required(envelope, "event_id")?)?;
    let timestamp = bind(required(envelope, "timestamp")?)?;
    let schema_version = bind(&get_or(envelope, "schema_version", Value::from(1)))?;
    let severity = bind(&get_or(envelope, "severity", Value::from("info")))?;

    if let Some(parent) = db_path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let conn = Connection::open(db_path)?;
    conn.busy_timeout(Duration::from_secs(5))?;
    // `PRAGMA journal_mode` returns a row, so it is read, not executed.
    conn.query_row("PRAGMA journal_mode = WAL", [], |_| Ok(()))?;

    let mut outcome = WriteOutcome {
        business_inserted: 0,
        ai_inserted: 0,
        raw_only: false,
    };

    if routes.business {
        conn.execute_batch(CREATE_BUSINESS)?;
        for stmt in BUSINESS_INDEXES {
            conn.execute_batch(stmt)?;
        }
        let trace_get = |k: &str| trace.get(k).cloned();
        // `ids.get("project_id") or trace.get("project_id")`
        let project_id = match &ids.project_id {
            Some(v) if truthy(v) => Some(v.clone()),
            _ => trace_get("project_id"),
        };
        let params = vec![
            event_id.clone(),
            SqlValue::Text(received_at.to_string()),
            event_type_sql.clone(),
            timestamp.clone(),
            schema_version.clone(),
            SqlValue::Text(trace_text.clone()),
            SqlValue::Text(payload_text.clone()),
            ids.correlation_id
                .clone()
                .map(SqlValue::Text)
                .unwrap_or(SqlValue::Null),
            opt(&project_id)?,
            opt(&trace_get("milestone_id"))?,
            opt(&trace_get("work_order_id"))?,
            opt(&trace_get("task_id"))?,
            severity.clone(),
            SqlValue::Text("ingestor".into()),
        ];
        outcome.business_inserted = conn.execute(
            "INSERT OR IGNORE INTO business_canonical_events \
             (event_id, received_at, event_type, event_timestamp, schema_version, \
              trace, payload, correlation_id, project_id, milestone_id, \
              work_order_id, task_id, severity, source) \
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params_from_iter(params),
        )?;
    }

    if routes.ai {
        conn.execute_batch(CREATE_AI)?;
        // Heal a table from before migration 156: the CREATE above is a no-op on it.
        let has_project_id = {
            let mut stmt = conn.prepare("PRAGMA table_info(ai_canonical_events)")?;
            let names = stmt.query_map([], |r| r.get::<_, String>(1))?;
            let mut found = false;
            for n in names {
                if n? == "project_id" {
                    found = true;
                }
            }
            found
        };
        if !has_project_id {
            conn.execute_batch("ALTER TABLE ai_canonical_events ADD COLUMN project_id TEXT")?;
        }
        for stmt in AI_INDEXES {
            conn.execute_batch(stmt)?;
        }
        let params = vec![
            event_id,
            SqlValue::Text(received_at.to_string()),
            event_type_sql.clone(),
            timestamp,
            schema_version,
            SqlValue::Text(trace_text),
            SqlValue::Text(payload_text),
            ids.correlation_id
                .clone()
                .map(SqlValue::Text)
                .unwrap_or(SqlValue::Null),
            opt(&ids.session_id)?,
            opt(&ids.skill_id)?,
            opt(&ids.workflow_id)?,
            opt(&ids.agent_id)?,
            opt(&ids.hook_id)?,
            opt(&ids.model_id)?,
            severity,
            SqlValue::Text("ingestor".into()),
            opt(&ids.project_id)?,
        ];
        outcome.ai_inserted = conn.execute(
            "INSERT OR IGNORE INTO ai_canonical_events \
             (event_id, received_at, event_type, event_timestamp, schema_version, \
              trace, payload, correlation_id, session_id, skill_id, \
              workflow_id, agent_id, hook_id, model_id, severity, source, \
              project_id) \
             VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params_from_iter(params),
        )?;
    }

    Ok(outcome)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn isoformat_matches_python_for_known_instants() {
        // datetime.fromtimestamp(0, UTC).isoformat()
        assert_eq!(isoformat(0, 0), "1970-01-01T00:00:00+00:00");
        // datetime(2026, 12, 27, 17, 48, 19, 123456, tzinfo=UTC).isoformat()
        assert_eq!(
            isoformat(1_798_393_699, 123_456),
            "2026-12-27T17:48:19.123456+00:00"
        );
        // a leap day
        assert_eq!(
            isoformat(951_782_400, 5),
            "2000-02-29T00:00:00.000005+00:00"
        );
    }

    #[test]
    fn truthiness_follows_python() {
        use serde_json::json;
        for falsy in [
            json!(null),
            json!(""),
            json!(0),
            json!(0.0),
            json!(false),
            json!([]),
            json!({}),
        ] {
            assert!(!truthy(&falsy), "{falsy}");
        }
        for truthy_v in [json!("x"), json!(1), json!(true), json!([0])] {
            assert!(truthy(&truthy_v), "{truthy_v}");
        }
    }
}
