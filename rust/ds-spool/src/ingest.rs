//! `spool.ingestor.ingest`: claim each event file, write it to the raw table and to the
//! dual-canonical tables, and file it under `processed/` or `failed/`.
//!
//! The control flow is the Python's, including its quirks: a failure after the claim calls
//! `_move_to_failed` with the original inbox path, which no longer exists, so the reason
//! is recorded and the file stays in `processing/`; a raw-write failure puts the file back
//! in the inbox first, so it is retried or filed properly.
//!
//! After the canonical write the event is projected into `execution_events` on a connection of
//! its own, and any failure there is ignored, as in Python.
//!
//! Not ported: `assert_may_create_database`, the refusal to create an authority where an
//! installed one was lost.

use std::path::{Path, PathBuf};
use std::time::Duration;

use ds_events::pyjson::dumps;
use ds_events::validator::py_repr;
use ds_events::writer::{bind, utc_isoformat_now};
use ds_events::{correlation::extract_correlation_ids, write_dual_canonical, EventsError};
use rusqlite::{Connection, ErrorCode};
use serde_json::{json, Value};

use crate::error::Result;
use crate::layout::{ensure_dirs, state_dir, SpoolState};

const REQUIRED_FIELDS: [&str; 4] = ["event_id", "event_type", "schema_version", "timestamp"];

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct IngestResult {
    pub processed: usize,
    pub failed: usize,
    pub skipped: usize,
    pub lock_error: bool,
}

/// What `_process_one` can raise, as the outer loop sees it.
enum Raised {
    Sqlite(rusqlite::Error),
    NotFound,
    Other(String),
}

impl From<std::io::Error> for Raised {
    fn from(e: std::io::Error) -> Self {
        if e.kind() == std::io::ErrorKind::NotFound {
            Raised::NotFound
        } else {
            Raised::Other(e.to_string())
        }
    }
}

impl From<rusqlite::Error> for Raised {
    fn from(e: rusqlite::Error) -> Self {
        Raised::Sqlite(e)
    }
}

impl From<EventsError> for Raised {
    fn from(e: EventsError) -> Self {
        match e {
            EventsError::Sqlite(s) => Raised::Sqlite(s),
            other => Raised::Other(other.to_string()),
        }
    }
}

/// Whether Python's `sqlite3` would have raised `OperationalError` for this failure.
fn is_operational(e: &rusqlite::Error) -> bool {
    match e {
        rusqlite::Error::SqliteFailure(f, _) => matches!(
            f.code,
            ErrorCode::PermissionDenied
                | ErrorCode::OperationAborted
                | ErrorCode::DatabaseBusy
                | ErrorCode::DatabaseLocked
                | ErrorCode::ReadOnly
                | ErrorCode::OperationInterrupted
                | ErrorCode::SystemIoFailure
                | ErrorCode::DiskFull
                | ErrorCode::CannotOpen
                | ErrorCode::FileLockingProtocolFailed
                | ErrorCode::SchemaChanged
                | ErrorCode::Unknown
        ),
        _ => false,
    }
}

fn python_type_name(v: &Value) -> &'static str {
    match v {
        Value::Null => "NoneType",
        Value::Bool(_) => "bool",
        Value::Number(n) if n.is_f64() => "float",
        Value::Number(_) => "int",
        Value::String(_) => "str",
        Value::Array(_) => "list",
        Value::Object(_) => "dict",
    }
}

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

/// `^ds-[a-z][a-z0-9-]*$`, with Python's `$` that also matches before a final newline.
fn skill_id_ok(s: &str) -> bool {
    let s = s.strip_suffix('\n').unwrap_or(s);
    let Some(rest) = s.strip_prefix("ds-") else {
        return false;
    };
    let mut bytes = rest.bytes();
    matches!(bytes.next(), Some(b) if b.is_ascii_lowercase())
        && bytes.all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

/// `_move_to_failed`: record why, then move the file; every failure is ignored.
fn move_to_failed(src: &Path, failed_dir: &Path, reason: &str) {
    let reasons = failed_dir.join("reasons");
    let name = src
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    let stem = src
        .file_stem()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    let body = dumps(&json!({"reason": reason, "file": name}));
    if std::fs::create_dir_all(&reasons).is_ok() {
        let _ = std::fs::write(reasons.join(format!("{stem}.reason.json")), body);
    }
    let _ = std::fs::rename(src, failed_dir.join(&name));
}

const RAW_TABLE: &str = r#"
            CREATE TABLE IF NOT EXISTS raw_claude_code_events (
                event_id TEXT PRIMARY KEY,
                received_at TEXT NOT NULL DEFAULT (datetime('now', 'utc')),
                event_type TEXT NOT NULL,
                event_timestamp TEXT NOT NULL,
                schema_version INTEGER NOT NULL DEFAULT 1,
                source_payload TEXT NOT NULL DEFAULT '{}',
                session_id TEXT,
                project_id TEXT,
                workflow_id TEXT,
                skill_id TEXT,
                agent_id TEXT,
                hook_id TEXT,
                tool_id TEXT,
                model_id TEXT,
                adapter_id TEXT,
                correlation_id TEXT
            )
        "#;

const RAW_INDEXES: [&str; 5] = [
    "CREATE INDEX IF NOT EXISTS idx_raw_cce_event_type ON raw_claude_code_events(event_type)",
    "CREATE INDEX IF NOT EXISTS idx_raw_cce_received_at ON raw_claude_code_events(received_at)",
    "CREATE INDEX IF NOT EXISTS idx_raw_cce_correlation_id ON raw_claude_code_events(correlation_id)",
    "CREATE INDEX IF NOT EXISTS idx_raw_cce_session_id ON raw_claude_code_events(session_id)",
    "CREATE INDEX IF NOT EXISTS idx_raw_cce_project_id ON raw_claude_code_events(project_id)",
];

/// `_write_to_raw_sqlite`.
fn write_raw(envelope: &Value, db_path: &Path) -> std::result::Result<(), Raised> {
    let ids = extract_correlation_ids(envelope)?;
    let received_at = utc_isoformat_now();
    let source_payload = dumps(envelope);
    if let Some(parent) = db_path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let conn = Connection::open(db_path)?;
    conn.busy_timeout(Duration::from_secs(5))?;
    conn.query_row("PRAGMA journal_mode = WAL", [], |_| Ok(()))?;
    conn.execute(RAW_TABLE, [])?;
    for sql in RAW_INDEXES {
        conn.execute(sql, [])?;
    }
    let get = |k: &str| envelope.get(k).cloned().unwrap_or(Value::Null);
    let opt = |v: &Option<Value>| bind(v.as_ref().unwrap_or(&Value::Null));
    let schema_version = envelope
        .get("schema_version")
        .cloned()
        .unwrap_or_else(|| json!(1));
    let correlation = ids
        .correlation_id
        .as_ref()
        .map(|s| Value::String(s.clone()));
    conn.execute(
        "INSERT OR IGNORE INTO raw_claude_code_events \
         (event_id, received_at, event_type, event_timestamp, schema_version, \
          source_payload, session_id, project_id, workflow_id, skill_id, \
          agent_id, hook_id, tool_id, model_id, adapter_id, correlation_id) \
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rusqlite::params_from_iter([
            bind(&get("event_id"))?,
            bind(&Value::String(received_at))?,
            bind(&get("event_type"))?,
            bind(&get("timestamp"))?,
            bind(&schema_version)?,
            bind(&Value::String(source_payload))?,
            opt(&ids.session_id)?,
            opt(&ids.project_id)?,
            opt(&ids.workflow_id)?,
            opt(&ids.skill_id)?,
            opt(&ids.agent_id)?,
            opt(&ids.hook_id)?,
            opt(&ids.tool_id)?,
            opt(&ids.model_id)?,
            opt(&ids.adapter_id)?,
            opt(&correlation)?,
        ]),
    )?;
    Ok(())
}

struct Dirs {
    processing: PathBuf,
    processed: PathBuf,
    failed: PathBuf,
}

fn process_one(
    event_file: &Path,
    dirs: &Dirs,
    db_path: &Path,
    result: &mut IngestResult,
) -> std::result::Result<(), Raised> {
    let file_name = event_file.file_name().unwrap_or_default();
    let processing_path = dirs.processing.join(file_name);
    std::fs::rename(event_file, &processing_path)?;

    let bytes = match std::fs::read(&processing_path) {
        Ok(b) => b,
        Err(e) => {
            move_to_failed(&processing_path, &dirs.failed, &format!("parse_error: {e}"));
            result.failed += 1;
            return Ok(());
        }
    };
    let text = String::from_utf8(bytes).map_err(|e| Raised::Other(e.to_string()))?;
    let data: Value = match serde_json::from_str(&text) {
        Ok(v) => v,
        Err(e) => {
            move_to_failed(&processing_path, &dirs.failed, &format!("parse_error: {e}"));
            result.failed += 1;
            return Ok(());
        }
    };
    let Value::Object(obj) = &data else {
        return Err(Raised::Other(format!(
            "'{}' object has no attribute 'keys'",
            python_type_name(&data)
        )));
    };

    let missing: Vec<String> = REQUIRED_FIELDS
        .iter()
        .filter(|f| !obj.contains_key(**f))
        .map(|f| py_repr(f))
        .collect();
    if !missing.is_empty() {
        move_to_failed(
            &processing_path,
            &dirs.failed,
            &format!("missing_fields: [{}]", missing.join(", ")),
        );
        result.failed += 1;
        return Ok(());
    }

    if obj.get("event_type").and_then(Value::as_str) == Some("skill.invoked") {
        let trace = match obj.get("trace") {
            Some(t) if truthy(t) => t.clone(),
            _ => Value::Object(Default::default()),
        };
        let Value::Object(trace) = &trace else {
            return Err(Raised::Other(format!(
                "'{}' object has no attribute 'get'",
                python_type_name(&trace)
            )));
        };
        let candidates = [
            obj.get("skill_id"),
            trace.get("skill_id"),
            trace.get("skill_specifier"),
        ];
        let skill = candidates
            .into_iter()
            .flatten()
            .find(|v| truthy(v))
            .cloned()
            .unwrap_or_else(|| Value::String(String::new()));
        let Value::String(skill) = &skill else {
            return Err(Raised::Other(format!(
                "expected string or bytes-like object, got '{}'",
                python_type_name(&skill)
            )));
        };
        if !skill_id_ok(skill) {
            move_to_failed(&processing_path, &dirs.failed, "malformed_skill_id");
            result.failed += 1;
            return Ok(());
        }
    }

    // Raw first. If it fails the file returns to the inbox so the next run retries it.
    if let Err(e) = write_raw(&data, db_path) {
        let _ = std::fs::rename(&processing_path, event_file);
        return Err(e);
    }
    write_dual_canonical(&data, db_path)?;
    let _ = project_execution(&data, db_path);

    std::fs::rename(&processing_path, dirs.processed.join(file_name))?;
    result.processed += 1;
    Ok(())
}

/// The best-effort execution-event projection: a connection of its own, committed only when a
/// row was written, and every error (including a failure to connect) left to the caller to drop.
fn project_execution(envelope: &Value, db_path: &Path) -> std::result::Result<(), Raised> {
    let conn = Connection::open(db_path)?;
    conn.busy_timeout(Duration::from_secs(5))?;
    conn.query_row("PRAGMA journal_mode = WAL", [], |_| Ok(()))?;
    conn.execute_batch("PRAGMA foreign_keys = OFF")?;
    ds_authority::execution::apply(&conn, envelope)
        .map(|_| ())
        .map_err(|e| Raised::Other(e.to_string()))
}

/// Every `*.json` in `dir`, in the order Python's `sorted(dir.glob("*.json"))` gives.
fn pending(dir: &Path) -> Vec<PathBuf> {
    let mut files: Vec<PathBuf> = std::fs::read_dir(dir)
        .into_iter()
        .flatten()
        .flatten()
        .map(|e| e.path())
        .filter(|p| {
            let n = p
                .file_name()
                .map(|n| n.to_string_lossy())
                .unwrap_or_default();
            if cfg!(windows) {
                n.to_lowercase().ends_with(".json")
            } else {
                n.ends_with(".json")
            }
        })
        .collect();
    let key = |p: &PathBuf| {
        let n = p.to_string_lossy().into_owned();
        if cfg!(windows) {
            n.to_lowercase()
        } else {
            n
        }
    };
    files.sort_by_key(key);
    files
}

/// Ingest every pending event file under `root` into the database at `db_path`.
pub fn ingest(root: &Path, db_path: &Path) -> Result<IngestResult> {
    ensure_dirs(root)?;
    let spool_dir = state_dir(SpoolState::Spool, root);
    let dirs = Dirs {
        processing: state_dir(SpoolState::Processing, root),
        processed: state_dir(SpoolState::Processed, root),
        failed: state_dir(SpoolState::Failed, root),
    };
    let mut result = IngestResult::default();

    for event_file in pending(&spool_dir) {
        if let Err(raised) = process_one(&event_file, &dirs, db_path, &mut result) {
            settle(raised, &event_file, &dirs.failed, db_path, &mut result);
        }
    }
    Ok(result)
}

/// `str(e)` as Python's `sqlite3` words it: rusqlite appends `: <path>` to a failure to open the
/// database, and Python does not.
fn sqlite_text(e: &rusqlite::Error, db_path: &Path) -> String {
    let msg = e.to_string();
    let suffix = format!(": {}", db_path.display());
    msg.strip_suffix(&suffix).map(str::to_string).unwrap_or(msg)
}

/// What the ingest loop does with a failure `process_one` raised.
fn settle(
    raised: Raised,
    event_file: &Path,
    failed_dir: &Path,
    db_path: &Path,
    result: &mut IngestResult,
) {
    match raised {
        Raised::Sqlite(e) if is_operational(&e) => {
            let msg = sqlite_text(&e, db_path);
            let lower = msg.to_lowercase();
            if lower.contains("locked") || lower.contains("busy") {
                result.lock_error = true;
                result.skipped += 1;
            } else {
                move_to_failed(event_file, failed_dir, &format!("sqlite_error: {msg}"));
                result.failed += 1;
            }
        }
        // Another run claimed the file between the listing and the rename: not a failure.
        Raised::NotFound => result.skipped += 1,
        Raised::Sqlite(e) => {
            move_to_failed(event_file, failed_dir, &sqlite_text(&e, db_path));
            result.failed += 1;
        }
        Raised::Other(reason) => {
            move_to_failed(event_file, failed_dir, &reason);
            result.failed += 1;
        }
    }
}

/// `ingest_pending`: ingest, then drop session files of processes that are gone.
pub fn ingest_pending(root: &Path, db_path: &Path) -> Result<IngestResult> {
    let r = ingest(root, db_path)?;
    crate::liveness::cleanup_stale_sessions(root);
    Ok(r)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn losing_the_claim_race_is_a_skip_not_a_failure() {
        let dir = tempfile::tempdir().unwrap();
        let ghost = dir.path().join("gone.json");
        let dirs = Dirs {
            processing: dir.path().join("processing"),
            processed: dir.path().join("processed"),
            failed: dir.path().join("failed"),
        };
        for d in [&dirs.processing, &dirs.processed, &dirs.failed] {
            std::fs::create_dir_all(d).unwrap();
        }
        let mut result = IngestResult::default();
        // The file the listing saw is gone by the time the claim renames it.
        let Err(raised) = process_one(&ghost, &dirs, &dir.path().join("x.db"), &mut result) else {
            panic!("a missing file cannot be claimed");
        };
        assert!(matches!(raised, Raised::NotFound));
        settle(
            raised,
            &ghost,
            &dirs.failed,
            &dir.path().join("x.db"),
            &mut result,
        );
        assert_eq!((result.skipped, result.failed), (1, 0));
        assert!(
            !dirs.failed.join("reasons").exists(),
            "a lost race records no failure reason"
        );
    }

    #[test]
    fn skill_ids_follow_the_python_pattern() {
        assert!(skill_id_ok("ds-scan"));
        assert!(skill_id_ok("ds-a1-b\n"));
        assert!(!skill_id_ok("ds-"));
        assert!(!skill_id_ok("ds-1a"));
        assert!(!skill_id_ok("DS-scan"));
        assert!(!skill_id_ok("ds-scan\n\n"));
        assert!(!skill_id_ok(""));
    }
}
