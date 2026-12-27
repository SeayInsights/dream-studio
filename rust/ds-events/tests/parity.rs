//! Parity between the Python event store and this crate.
//!
//! The same envelopes go through Python's `_write_to_dual_canonical` and through
//! `write_dual_canonical`, into two databases, and every row is compared, column by column
//! and by SQLite storage class. The reader is compared to `EventStore.query_events` on the
//! same database. Skipped, with a message, when no Python 3.11+ that can import `core` is
//! found; set `DS_PYTHON` to choose one.

use std::path::{Path, PathBuf};
use std::process::Command;

use ds_events::routes::{registered, Routes};
use ds_events::{query_events, write_dual_canonical_at, EventQuery};
use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .expect("repo root")
}

fn python() -> Option<String> {
    let candidates = std::env::var("DS_PYTHON")
        .ok()
        .into_iter()
        .chain(["python3", "python", "py"].map(String::from));
    candidates.into_iter().find(|exe| {
        Command::new(exe)
            .args([
                "-c",
                "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)",
            ])
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
    })
}

/// Run `code` with the repository importable; `Err` carries stderr.
fn py(exe: &str, code: &str, args: &[&str]) -> Result<String, String> {
    let out = Command::new(exe)
        .current_dir(repo_root())
        .env("PYTHONPATH", repo_root())
        .env("DREAM_STUDIO_CREATE_AUTHORITY", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .args(["-c", code])
        .args(args)
        .output()
        .map_err(|e| e.to_string())?;
    if !out.status.success() {
        return Err(String::from_utf8_lossy(&out.stderr).into_owned());
    }
    Ok(String::from_utf8_lossy(&out.stdout).into_owned())
}

/// A usable Python, or `None` after saying why the test is being skipped.
fn usable_python() -> Option<String> {
    let Some(exe) = python() else {
        eprintln!("skipped: no Python >= 3.11 on PATH (set DS_PYTHON)");
        return None;
    };
    match py(
        &exe,
        "import core.event_store.event_store, spool.ingestor",
        &[],
    ) {
        Ok(_) => Some(exe),
        Err(e) if e.contains("ModuleNotFoundError") => {
            eprintln!("skipped: {exe} cannot import the dream-studio packages: {e}");
            None
        }
        Err(e) => panic!("python import failed: {e}"),
    }
}

const BOOTSTRAP: &str = "import sys; from pathlib import Path; \
    from core.config.sqlite_bootstrap import bootstrap_database; \
    bootstrap_database(Path(sys.argv[1]))";

const PY_WRITE: &str = "import json, sys; from pathlib import Path; \
    from spool.ingestor import _write_to_dual_canonical; \
    [ _write_to_dual_canonical(e, Path(sys.argv[2])) for e in json.load(open(sys.argv[1], encoding='utf-8')) ]";

const PY_QUERY: &str = "import json, sqlite3, sys; \
    from core.event_store.event_store import EventStore; \
    conn = sqlite3.connect(sys.argv[1]); \
    store = EventStore(sys.argv[1], validator=None, shared_connection=conn); \
    kwargs = json.loads(sys.argv[2]); \
    print(json.dumps(store.query_events(**kwargs)))";

fn route_class(want: Routes) -> &'static str {
    let mut names: Vec<&str> = registered()
        .filter(|(_, r)| *r == want)
        .map(|(n, _)| n)
        .collect();
    names.sort_unstable();
    names
        .first()
        .copied()
        .unwrap_or_else(|| panic!("the registry has no event type routed to {want:?}"))
}

fn envelopes() -> Vec<Value> {
    let business = route_class(Routes {
        business: true,
        ai: false,
    });
    let ai = route_class(Routes {
        business: false,
        ai: true,
    });
    let both = route_class(Routes {
        business: true,
        ai: true,
    });
    let raw = route_class(Routes {
        business: false,
        ai: false,
    });
    vec![
        json!({"event_id": "e1", "event_type": business, "timestamp": "2026-01-01T00:00:01Z",
               "trace": {"project_id": "p1", "milestone_id": "m1", "work_order_id": "w1", "task_id": "t1"},
               "payload": {"note": "café 😀", "n": [1, 2.5, null, true]}}),
        json!({"event_id": "e2", "event_type": ai, "timestamp": "2026-01-01T00:00:02Z",
               "trace": {"session_id": "s1", "skill_id": "ds-scan", "agent_id": "a1",
                         "hook_id": "h1", "tool_id": "Read", "stream_id": "wf1"},
               "payload": {"model": "claude-x"}}),
        json!({"event_id": "e3", "event_type": both, "timestamp": "2026-01-01T00:00:03Z",
               "schema_version": 2, "severity": "warn",
               "trace": "{\"session_id\": \"s2\", \"project_id\": \"p2\"}",
               "payload": {"a": {"b": {"c": "d"}}}}),
        json!({"event_id": "e4", "event_type": raw, "timestamp": "2026-01-01T00:00:04Z"}),
        json!({"event_id": "e5", "event_type": "zz.not.registered", "timestamp": "2026-01-01T00:00:05Z",
               "trace": {"session_id": "s3"}, "payload": {}}),
        json!({"event_id": "e1", "event_type": business, "timestamp": "2026-01-01T00:00:06Z",
               "payload": {"replayed": true}}),
        json!({"event_id": "e7", "event_type": both, "timestamp": "2026-01-01T00:00:07Z",
               "trace": {"session_id": 42, "project_id": 0, "agent_id": false}, "payload": {}}),
        json!({"event_id": "e8", "event_type": both, "timestamp": "2026-01-01T00:00:08Z",
               "project_id": "top", "payload": {"session_id": "ps", "agent_id": "pa"}}),
        json!({"event_id": "e10", "event_type": both, "timestamp": "2026-01-01T00:00:10Z",
               "project_id": "", "trace": {"project_id": "from-trace"}, "payload": {}}),
        // A null event_type is NULL (and the NOT NULL column skips the row); a number is stored as text.
        json!({"event_id": "e11", "event_type": null, "timestamp": "2026-01-01T00:00:11Z", "payload": {}}),
        json!({"event_id": "e12", "event_type": 55, "timestamp": "2026-01-01T00:00:12Z", "payload": {}}),
        json!({"event_id": "e9", "event_type": both, "timestamp": "2026-01-01T00:00:09Z",
               "trace": "garbage", "payload": "{\"session_id\": \"from-text\"}"}),
    ]
}

/// Every row of `table`, each cell as `storage-class:value`, `received_at` replaced by a
/// placeholder once its shape has been checked.
fn dump_table(db: &Path, table: &str) -> Vec<Vec<String>> {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let mut stmt = conn
        .prepare(&format!("SELECT * FROM {table} ORDER BY event_id"))
        .unwrap();
    let names: Vec<String> = stmt.column_names().iter().map(|s| s.to_string()).collect();
    let mut rows = stmt.query([]).unwrap();
    let mut out = Vec::new();
    while let Some(row) = rows.next().unwrap() {
        let mut cells = Vec::new();
        for (i, name) in names.iter().enumerate() {
            let cell = match row.get_ref(i).unwrap() {
                ValueRef::Null => "null".to_string(),
                ValueRef::Integer(n) => format!("int:{n}"),
                ValueRef::Real(f) => format!("real:{f}"),
                ValueRef::Text(t) => format!("text:{}", String::from_utf8_lossy(t)),
                ValueRef::Blob(_) => "blob".to_string(),
            };
            if name == "received_at" {
                let ts = cell.trim_start_matches("text:");
                let b = ts.as_bytes();
                assert!(
                    ts.len() >= 25 && b[4] == b'-' && b[10] == b'T' && ts.ends_with("+00:00"),
                    "received_at is not a Python isoformat UTC stamp: {ts}"
                );
                cells.push("<received_at>".to_string());
            } else {
                cells.push(format!("{name}={cell}"));
            }
        }
        out.push(cells);
    }
    out
}

fn schema_objects(db: &Path) -> Vec<(String, Option<String>)> {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let mut stmt = conn
        .prepare(
            "SELECT name, sql FROM sqlite_master \
             WHERE name LIKE '%canonical_events%' OR name LIKE 'idx_bce_%' OR name LIKE 'idx_ace_%' \
             ORDER BY name",
        )
        .unwrap();
    stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
        .unwrap()
        .map(Result::unwrap)
        .collect()
}

fn write_events_file(dir: &Path) -> PathBuf {
    let path = dir.join("events.json");
    std::fs::write(&path, serde_json::to_string(&envelopes()).unwrap()).unwrap();
    path
}

fn rust_write_all(db: &Path) {
    for e in envelopes() {
        write_dual_canonical_at(&e, db, "2026-12-27T17:48:19.123456+00:00").unwrap();
    }
}

#[test]
fn routes_json_matches_the_python_registry() {
    let Some(exe) = usable_python() else { return };
    let generated = Command::new(&exe)
        .current_dir(repo_root())
        .env("PYTHONIOENCODING", "utf-8")
        .args(["rust/ds-events/tools/gen_routes.py", "--stdout"])
        .output()
        .expect("run gen_routes.py");
    assert!(
        generated.status.success(),
        "{}",
        String::from_utf8_lossy(&generated.stderr)
    );
    let fresh = String::from_utf8(generated.stdout)
        .unwrap()
        .replace("\r\n", "\n");
    let checked_in =
        std::fs::read_to_string(Path::new(env!("CARGO_MANIFEST_DIR")).join("routes.json"))
            .unwrap()
            .replace("\r\n", "\n");
    assert_eq!(
        checked_in, fresh,
        "routes.json is stale: run `py rust/ds-events/tools/gen_routes.py` and commit it"
    );
}

#[test]
fn writer_matches_python_on_a_migrated_database() {
    let Some(exe) = usable_python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let events = write_events_file(dir.path());
    let (py_db, rs_db) = (dir.path().join("py.db"), dir.path().join("rs.db"));
    py(&exe, BOOTSTRAP, &[py_db.to_str().unwrap()]).unwrap();
    py(&exe, BOOTSTRAP, &[rs_db.to_str().unwrap()]).unwrap();

    py(
        &exe,
        PY_WRITE,
        &[events.to_str().unwrap(), py_db.to_str().unwrap()],
    )
    .unwrap();
    rust_write_all(&rs_db);

    for table in ["business_canonical_events", "ai_canonical_events"] {
        let (a, b) = (dump_table(&py_db, table), dump_table(&rs_db, table));
        assert!(
            !a.is_empty(),
            "{table}: python wrote nothing, the fixture is wrong"
        );
        assert_eq!(a, b, "{table} differs between python and rust");
    }
}

#[test]
fn writer_matches_python_on_an_empty_database_it_has_to_create_tables_in() {
    let Some(exe) = usable_python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let events = write_events_file(dir.path());
    let (py_db, rs_db) = (dir.path().join("py.db"), dir.path().join("rs.db"));

    py(
        &exe,
        PY_WRITE,
        &[events.to_str().unwrap(), py_db.to_str().unwrap()],
    )
    .unwrap();
    rust_write_all(&rs_db);

    assert_eq!(
        schema_objects(&py_db),
        schema_objects(&rs_db),
        "created schema differs"
    );
    for table in ["business_canonical_events", "ai_canonical_events"] {
        assert_eq!(
            dump_table(&py_db, table),
            dump_table(&rs_db, table),
            "{table}"
        );
    }
}

#[test]
fn writer_heals_an_ai_table_from_before_migration_156() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("old.db");
    {
        let conn = Connection::open(&db).unwrap();
        conn.execute_batch(
            "CREATE TABLE ai_canonical_events (
                event_id TEXT PRIMARY KEY,
                received_at TEXT NOT NULL DEFAULT (datetime('now', 'utc')),
                event_type TEXT NOT NULL, event_timestamp TEXT NOT NULL,
                schema_version INTEGER NOT NULL DEFAULT 1,
                trace JSON NOT NULL DEFAULT '{}', payload JSON NOT NULL DEFAULT '{}',
                correlation_id TEXT, session_id TEXT, skill_id TEXT, workflow_id TEXT,
                agent_id TEXT, hook_id TEXT, model_id TEXT,
                severity TEXT NOT NULL DEFAULT 'info', source TEXT NOT NULL DEFAULT 'ingestor');",
        )
        .unwrap();
    }
    let ai = route_class(Routes {
        business: false,
        ai: true,
    });
    let e = json!({"event_id": "x", "event_type": ai, "timestamp": "t", "project_id": "p9"});
    let out = write_dual_canonical_at(&e, &db, "2026-01-01T00:00:00+00:00").unwrap();
    assert_eq!(out.ai_inserted, 1);
    let conn = Connection::open(&db).unwrap();
    let pid: String = conn
        .query_row("SELECT project_id FROM ai_canonical_events", [], |r| {
            r.get(0)
        })
        .unwrap();
    assert_eq!(pid, "p9");
}

#[test]
fn replaying_an_event_inserts_nothing() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("a.db");
    let both = route_class(Routes {
        business: true,
        ai: true,
    });
    let e = json!({"event_id": "dup", "event_type": both, "timestamp": "t"});
    let first = write_dual_canonical_at(&e, &db, "2026-01-01T00:00:00+00:00").unwrap();
    let again = write_dual_canonical_at(&e, &db, "2026-01-01T00:00:00+00:00").unwrap();
    assert_eq!((first.business_inserted, first.ai_inserted), (1, 1));
    assert_eq!((again.business_inserted, again.ai_inserted), (0, 0));
}

#[test]
fn an_envelope_without_an_event_id_is_an_error_not_a_row() {
    let dir = tempfile::tempdir().unwrap();
    let both = route_class(Routes {
        business: true,
        ai: true,
    });
    let e = json!({"event_type": both, "timestamp": "t"});
    assert!(write_dual_canonical_at(&e, &dir.path().join("a.db"), "x").is_err());
}

#[test]
fn reader_matches_python_query_events() {
    let Some(exe) = usable_python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let events = write_events_file(dir.path());
    let db = dir.path().join("q.db");
    py(&exe, BOOTSTRAP, &[db.to_str().unwrap()]).unwrap();
    py(
        &exe,
        PY_WRITE,
        &[events.to_str().unwrap(), db.to_str().unwrap()],
    )
    .unwrap();

    let business = route_class(Routes {
        business: true,
        ai: false,
    });
    let prefix = format!(
        "{}%",
        &business[..business.find('.').unwrap_or(business.len())]
    );
    let cases: Vec<(Value, EventQuery)> = vec![
        (json!({}), EventQuery::default()),
        (
            json!({"event_type": prefix}),
            EventQuery {
                event_type: Some(prefix.clone()),
                ..Default::default()
            },
        ),
        (
            json!({"start_time": "2026-01-01T00:00:03Z", "end_time": "2026-01-01T00:00:08Z"}),
            EventQuery {
                start_time: Some("2026-01-01T00:00:03Z".into()),
                end_time: Some("2026-01-01T00:00:08Z".into()),
                ..Default::default()
            },
        ),
        (
            json!({"trace_filter": {"session_id": "s1"}}),
            EventQuery {
                trace_filter: vec![("session_id".into(), json!("s1"))],
                ..Default::default()
            },
        ),
        (
            json!({"limit": 2}),
            EventQuery {
                limit: 2,
                ..Default::default()
            },
        ),
        (
            json!({"event_type": ""}),
            EventQuery {
                event_type: Some(String::new()),
                ..Default::default()
            },
        ),
    ];

    let conn = Connection::open_with_flags(&db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    for (kwargs, query) in cases {
        let expected: Value = serde_json::from_str(
            &py(&exe, PY_QUERY, &[db.to_str().unwrap(), &kwargs.to_string()]).unwrap(),
        )
        .unwrap();
        let got = Value::Array(query_events(&conn, &query).unwrap());
        assert!(
            expected.as_array().map(|a| !a.is_empty()).unwrap_or(false),
            "{kwargs}: python returned nothing"
        );
        assert_eq!(got, expected, "query {kwargs} differs");
    }
}

#[test]
fn a_trace_filter_key_cannot_carry_sql() {
    let conn = Connection::open_in_memory().unwrap();
    let q = EventQuery {
        trace_filter: vec![("a') OR 1=1 --".into(), json!("x"))],
        ..Default::default()
    };
    assert!(matches!(
        query_events(&conn, &q),
        Err(ds_events::EventsError::BadTraceKey(_))
    ));
}
