//! Parity between the Python event store and this crate.
//!
//! The same envelopes go through `write_dual_canonical` into a database and every row is
//! compared, column by column and by SQLite storage class, with what Python's
//! `_write_to_dual_canonical` left, recorded once in `tests/golden/` (see `ds-golden`;
//! `rust/tools/regen-golden.sh` re-records it from the Python reference). The reader is
//! compared to `EventStore.query_events`'s recorded answers. No Python runs in a normal
//! `cargo test`.

use std::path::{Path, PathBuf};

use ds_events::routes::{registered, Routes};
use ds_events::validator::Validator;
use ds_events::{query_events, write_dual_canonical_at, EventQuery, EventStore};
use ds_golden::{assert_same, golden, repo_root, rust_bootstrap, Python};
use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};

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

/// What the writer left in the two canonical tables, plus (for a database it had to create
/// tables in) the schema of the objects it created.
fn observe(db: &Path, with_schema: bool) -> Value {
    let mut out = json!({
        "business_canonical_events": dump_table(db, "business_canonical_events"),
        "ai_canonical_events": dump_table(db, "ai_canonical_events"),
    });
    if with_schema {
        out["schema"] = json!(schema_objects(db));
    }
    out
}

fn python_write(py: &Python, db: &Path) {
    let dir = tempfile::tempdir().unwrap();
    let events = write_events_file(dir.path());
    py.run(PY_WRITE, &[events.to_str().unwrap(), db.to_str().unwrap()]);
}

#[test]
fn routes_json_matches_the_python_registry() {
    // `routes.json` is what the port reads; the Python registry it was generated from is
    // compared only when `DS_GOLDEN=check`.
    ds_golden::when_checking(|py| {
        let fresh = py
            .script("rust/ds-events/tools/gen_routes.py", &["--stdout"])
            .replace("\r\n", "\n");
        let checked_in =
            std::fs::read_to_string(Path::new(env!("CARGO_MANIFEST_DIR")).join("routes.json"))
                .unwrap()
                .replace("\r\n", "\n");
        assert_eq!(
            checked_in, fresh,
            "routes.json is stale: run `py rust/ds-events/tools/gen_routes.py` and commit it"
        );
    });
}

#[test]
fn writer_matches_python_on_a_migrated_database() {
    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        "writer_migrated",
        &json!(envelopes()),
        |py| {
            let dir = tempfile::tempdir().unwrap();
            let db = dir.path().join("py.db");
            py.bootstrap(&db);
            python_write(py, &db);
            observe(&db, false)
        },
    );
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("rs.db");
    rust_bootstrap(&db);
    rust_write_all(&db);
    for table in ["business_canonical_events", "ai_canonical_events"] {
        assert!(
            !want[table].as_array().unwrap().is_empty(),
            "{table}: python wrote nothing, the fixture is wrong"
        );
    }
    assert_same(&observe(&db, false), &want, "writer on a migrated database");
}

#[test]
fn writer_matches_python_on_an_empty_database_it_has_to_create_tables_in() {
    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        "writer_empty",
        &json!(envelopes()),
        |py| {
            let dir = tempfile::tempdir().unwrap();
            let db = dir.path().join("py.db");
            python_write(py, &db);
            observe(&db, true)
        },
    );
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("rs.db");
    rust_write_all(&db);
    assert_same(&observe(&db, true), &want, "writer on an empty database");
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
    let kwargs: Vec<&Value> = cases.iter().map(|(k, _)| k).collect();

    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        "reader",
        &json!({"events": envelopes(), "queries": kwargs}),
        |py| {
            let dir = tempfile::tempdir().unwrap();
            let db = dir.path().join("q.db");
            py.bootstrap(&db);
            python_write(py, &db);
            Value::Array(
                cases
                    .iter()
                    .map(|(k, _)| {
                        serde_json::from_str(
                            &py.run(PY_QUERY, &[db.to_str().unwrap(), &k.to_string()]),
                        )
                        .unwrap()
                    })
                    .collect(),
            )
        },
    );

    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("q.db");
    rust_bootstrap(&db);
    rust_write_all(&db);
    let conn = Connection::open_with_flags(&db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let got = Value::Array(
        cases
            .iter()
            .map(|(_, query)| Value::Array(query_events(&conn, query).unwrap()))
            .collect(),
    );
    for (i, expected) in want.as_array().unwrap().iter().enumerate() {
        assert!(
            expected.as_array().map(|a| !a.is_empty()).unwrap_or(false),
            "{}: python returned nothing",
            cases[i].0
        );
    }
    assert_same(&got, &want, "query_events");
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

const PY_STORE_WRITE: &str = r#"
import json, sys
from core.event_store.event_store import EventStore
from core.validation.event_validator import EventValidator
tax, schema, events_file, db, emit = sys.argv[1:6]
store = EventStore(db, EventValidator(tax, schema), emit_validation_failures=(emit == "1"))
out = []
for e in json.load(open(events_file, encoding='utf-8')):
    try:
        out.append({"written": store.write_event(e)})
    except Exception as exc:
        out.append({"raised": type(exc).__name__})
print(json.dumps(out))
"#;

fn store_events(allowed: &str) -> Vec<Value> {
    let ok = |id: &str, ty: &str| {
        json!({"event_id": id, "event_type": ty, "timestamp": "2026-02-01T10:00:00Z",
               "trace": {"project_id": "p1"}, "severity": "info", "payload": {"k": 1}})
    };
    let mut no_trace = ok("123e4567-e89b-12d3-a456-426614174011", allowed);
    no_trace["event_type"] = json!("not.in.taxonomy");
    no_trace.as_object_mut().unwrap().remove("trace");
    let mut null_trace = ok("123e4567-e89b-12d3-a456-426614174012", "not.in.taxonomy");
    null_trace["trace"] = json!(null);
    let mut no_type = ok("123e4567-e89b-12d3-a456-426614174013", allowed);
    no_type.as_object_mut().unwrap().remove("event_type");
    let mut bad_severity = ok("123e4567-e89b-12d3-a456-426614174014", allowed);
    bad_severity["severity"] = json!("fatal");
    vec![
        ok("123e4567-e89b-12d3-a456-426614174001", allowed),
        // The same event again: valid, and the writer ignores the replay.
        ok("123e4567-e89b-12d3-a456-426614174001", allowed),
        ok("123e4567-e89b-12d3-a456-426614174002", allowed),
        no_trace,
        null_trace,
        no_type,
        bad_severity,
        // An invalid failure event: refused, and no failure event is emitted for it.
        ok("not-a-uuid", "event.validation.failed"),
        // A valid one: written like any other.
        ok(
            "123e4567-e89b-12d3-a456-426614174003",
            "event.validation.failed",
        ),
    ]
}

/// The comparable form of the failure events a store emitted: their ids and timestamps are
/// random or clock-bound, and the schema wording differs between the two libraries.
fn failure_events(db: &Path) -> Vec<Value> {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let mut out = Vec::new();
    for table in ["business_canonical_events", "ai_canonical_events"] {
        let mut stmt = conn
            .prepare(&format!(
                "SELECT event_type, trace, payload, severity, event_timestamp FROM {table} \
                 WHERE json_extract(payload, '$.invalid_event_type') IS NOT NULL"
            ))
            .unwrap();
        let rows = stmt
            .query_map([], |r| {
                let payload: String = r.get(2)?;
                let payload: Value = serde_json::from_str(&payload).unwrap();
                let errors: Vec<String> = payload["errors"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|e| {
                        let e = e.as_str().unwrap();
                        if e.starts_with("Schema validation failed:") {
                            "Schema validation failed:".to_string()
                        } else {
                            e.to_string()
                        }
                    })
                    .collect();
                Ok(json!({"table": table, "event_type": r.get::<_, String>(0)?,
                          "trace": r.get::<_, Option<String>>(1)?, "severity": r.get::<_, String>(3)?,
                          "invalid_event_type": payload["invalid_event_type"], "errors": errors,
                          // a UTC stamp with a Z suffix, as `isoformat().replace("+00:00", "Z")` gives
                          "z_stamp": r.get::<_, String>(4).map(|t| t.ends_with('Z') && !t.contains("+00:00"))?}))
            })
            .unwrap();
        out.extend(rows.map(Result::unwrap));
    }
    out.sort_by_key(|v| v.to_string());
    out
}

fn store_run(emit: bool) {
    let root = repo_root();
    let taxonomy = root.join("docs/canonical/event_taxonomy_v1.json");
    let schema = root.join("docs/canonical/canonical_event_v1_schema.json");
    let validator = Validator::load(&taxonomy, &schema).unwrap();
    let allowed = validator.allowed_event_types()[0].to_string();
    let events = store_events(&allowed);

    // The comparable form of a store run: each write's verdict, the valid events as stored
    // (emitted failure events carry a random id and the clock, so they are compared on
    // everything else), and the failure events.
    let observe_db = |db: &Path| -> Value {
        let mut out = serde_json::Map::new();
        for table in ["business_canonical_events", "ai_canonical_events"] {
            let rows: Vec<Vec<String>> = dump_table(db, table)
                .into_iter()
                .filter(|row| {
                    !row.iter()
                        .any(|c| c.starts_with("payload=text:") && c.contains("invalid_event_type"))
                })
                .collect();
            out.insert(table.into(), json!(rows));
        }
        out.insert("failure_events".into(), json!(failure_events(db)));
        Value::Object(out)
    };

    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        if emit {
            "store_emit_on"
        } else {
            "store_emit_off"
        },
        &json!({"events": events, "emit": emit}),
        |py| {
            let dir = tempfile::tempdir().unwrap();
            let file = dir.path().join("events.json");
            std::fs::write(&file, serde_json::to_vec(&events).unwrap()).unwrap();
            let db = dir.path().join("py.db");
            py.bootstrap(&db);
            let results: Vec<Value> = serde_json::from_str(&py.run(
                PY_STORE_WRITE,
                &[
                    taxonomy.to_str().unwrap(),
                    schema.to_str().unwrap(),
                    file.to_str().unwrap(),
                    db.to_str().unwrap(),
                    if emit { "1" } else { "0" },
                ],
            ))
            .unwrap();
            // The port does not name Python's exception classes.
            let results: Vec<Value> = results
                .into_iter()
                .map(|w| {
                    if w.get("raised").is_some() {
                        json!({"raised": "error"})
                    } else {
                        w
                    }
                })
                .collect();
            json!({"results": results, "db": observe_db(&db)})
        },
    );

    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("rs.db");
    rust_bootstrap(&db);
    let store = EventStore::new(&db, validator, emit);
    let results: Vec<Value> = events
        .iter()
        .enumerate()
        .map(|(i, e)| {
            match store.write_event_at(
                e,
                "2026-12-27T17:48:19.123456+00:00",
                &format!("00000000-0000-4000-8000-{i:012}"),
            ) {
                Ok(written) => json!({"written": written}),
                Err(_) => json!({"raised": "error"}),
            }
        })
        .collect();
    assert!(
        results.iter().any(|g| g["written"] == json!(true))
            && results.iter().any(|g| g["written"] == json!(false)),
        "the scenario must include a written and a refused event"
    );
    assert_same(
        &json!({"results": results, "db": observe_db(&db)}),
        &want,
        "store write_event",
    );
    let failures = want["db"]["failure_events"].as_array().unwrap().len();
    if emit {
        assert!(
            failures >= 4,
            "expected failure events for the rejected events, got {failures}"
        );
    } else {
        assert!(failures == 0, "no failure events when emission is off");
    }
}

#[test]
fn store_write_event_matches_python_and_emits_failure_events() {
    store_run(true);
}

#[test]
fn store_write_event_matches_python_with_emission_off() {
    store_run(false);
}
