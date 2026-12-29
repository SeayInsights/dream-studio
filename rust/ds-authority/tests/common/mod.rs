//! Shared harness for the projection parity tests: the same events on the same clock into a
//! head-schema database by the port, compared row by row and return by return with what the
//! Python projection did, recorded once in `tests/golden/` (see `ds-golden`;
//! `rust/tools/regen-golden.sh` re-records it from the Python reference).

#![allow(dead_code)]

use std::path::{Path, PathBuf};

use ds_authority::AuthorityError;
use ds_golden::{assert_same, golden, rust_bootstrap};
use rusqlite::types::ValueRef;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};

// Live-Python helpers kept for the parity tests that still compare against the running reference
// (`close_gates_parity`, `artifacts_parity`, `pytext_parity`); the projection tests above use fixtures.
pub fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .expect("repo root")
}

fn python() -> Option<String> {
    let candidates = ds_golden::hermetic::input("DS_PYTHON")
        .into_iter()
        .chain(["python3", "python", "py"].map(String::from));
    candidates.into_iter().find(|exe| {
        ds_golden::hermetic::command(exe)
            .args([
                "-c",
                "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)",
            ])
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
    })
}

pub fn py(exe: &str, code: &str, args: &[&str]) -> Result<String, String> {
    let out = ds_golden::hermetic::command(exe)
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

pub fn usable_python() -> Option<String> {
    let Some(exe) = python() else {
        eprintln!("skipped: no Python >= 3.11 on PATH (set DS_PYTHON)");
        return None;
    };
    match py(&exe, "import core.projections.framework", &[]) {
        Ok(_) => Some(exe),
        Err(e) if e.contains("ModuleNotFoundError") => {
            eprintln!("skipped: {exe} cannot import the dream-studio packages: {e}");
            None
        }
        Err(e) => panic!("python import failed: {e}"),
    }
}

const PY_REPLAY: &str = r#"
import datetime as d, importlib, json, sqlite3, sys
module, cls = sys.argv[1].split(":")
mod = importlib.import_module(module)
CURRENT = [None]
class FakeDT(d.datetime):
    @classmethod
    def now(cls, tz=None):
        return d.datetime.fromisoformat(CURRENT[0])
mod.datetime = FakeDT
events = json.load(open(sys.argv[2], encoding='utf-8'))
clocks = json.loads(sys.argv[4])
conn = sqlite3.connect(sys.argv[3])
conn.execute("PRAGMA foreign_keys = ON")
proj = getattr(mod, cls)()
out = []
for i, e in enumerate(events):
    CURRENT[0] = clocks[i]
    try:
        out.append(proj.handle(e, conn))
    except sqlite3.Error as exc:
        out.append("error:sqlite")
    except Exception as exc:
        out.append("error:" + type(exc).__name__)
conn.commit()
print(json.dumps(out))
"#;

fn clock(i: usize) -> String {
    format!("2030-01-01T00:{:02}:{:02}+00:00", i / 60, i % 60)
}

pub fn dump(db: &Path, table: &str, order: &str) -> Vec<Vec<String>> {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let mut stmt = conn
        .prepare(&format!("SELECT * FROM {table} ORDER BY {order}"))
        .unwrap();
    let names: Vec<String> = stmt.column_names().iter().map(|s| s.to_string()).collect();
    let mut rows = stmt.query([]).unwrap();
    let mut out = Vec::new();
    while let Some(row) = rows.next().unwrap() {
        out.push(
            names
                .iter()
                .enumerate()
                .map(|(i, n)| {
                    let cell = match row.get_ref(i).unwrap() {
                        ValueRef::Null => "null".to_string(),
                        ValueRef::Integer(v) => format!("int:{v}"),
                        ValueRef::Real(f) => format!("real:{f}"),
                        ValueRef::Text(t) => format!("text:{}", String::from_utf8_lossy(t)),
                        ValueRef::Blob(_) => "blob".to_string(),
                    };
                    format!("{n}={cell}")
                })
                .collect(),
        );
    }
    out
}

pub type Apply = fn(&Connection, &Value, &str) -> ds_authority::Result<usize>;

/// Run `evs` through the port into a seeded head-schema database and compare the per-event
/// return values and every row of `table` with the recorded Python run (the fixture is named
/// after `table`). Returns the recorded return values.
pub fn run(
    class: &str,
    table: &str,
    key: &str,
    evs: &[Value],
    apply: Apply,
    seed: fn(&Path),
) -> Vec<Value> {
    let dir = tempfile::tempdir().unwrap();
    let rs_db = dir.path().join("rs.db");
    rust_bootstrap(&rs_db);
    seed(&rs_db);
    let clocks: Vec<String> = (0..evs.len()).map(clock).collect();

    // The seed is part of the scenario: a change to it must re-record the fixture.
    let inputs = json!({"class": class, "table": table, "events": evs, "clocks": clocks,
                        "seeded": dump(&rs_db, table, key)});
    let want = golden(env!("CARGO_MANIFEST_DIR"), table, &inputs, |py| {
        let py_db = dir.path().join("py.db");
        py.bootstrap(&py_db);
        seed(&py_db);
        let file = dir.path().join("events.json");
        std::fs::write(&file, serde_json::to_vec(evs).unwrap()).unwrap();
        let results: Value = serde_json::from_str(&py.run(
            PY_REPLAY,
            &[
                class,
                file.to_str().unwrap(),
                py_db.to_str().unwrap(),
                &serde_json::to_string(&clocks).unwrap(),
            ],
        ))
        .unwrap();
        json!({"results": results, "rows": dump(&py_db, table, key)})
    });

    let conn = Connection::open(&rs_db).unwrap();
    conn.pragma_update(None, "foreign_keys", "ON").unwrap();
    let got: Vec<Value> = evs
        .iter()
        .enumerate()
        .map(|(i, e)| match apply(&conn, e, &clocks[i]) {
            Ok(n) => json!(n),
            Err(AuthorityError::Sqlite(_)) => json!("error:sqlite"),
            // Python's sqlite3 raises ProgrammingError (an sqlite3.Error) for a dict or list
            // parameter; the port refuses the same value before binding it.
            Err(AuthorityError::Unbindable { why, .. }) if why.contains("container") => {
                json!("error:sqlite")
            }
            Err(other) => panic!("event {} unexpectedly refused: {other}", e["event_id"]),
        })
        .collect();
    drop(conn);

    assert_same(&json!(got), &want["results"], "per-event return values");
    assert_same(&json!(dump(&rs_db, table, key)), &want["rows"], table);
    let rows = want["rows"].as_array().unwrap().len();
    assert!(rows >= 5, "scenario produced only {rows} rows");
    want["results"].as_array().unwrap().clone()
}

/// The scenario must include an event the database refuses, or a refusal could be lost.
pub fn assert_has_rejection(results: &[Value]) {
    assert!(
        results.iter().any(|v| v == &json!("error:sqlite")),
        "the scenario must include a rejected event"
    );
}

pub fn ev(id: &str, ty: &str, n: usize, top: Value, payload: Value) -> Value {
    let mut e = json!({"event_id": id, "event_type": ty,
                       "event_timestamp": format!("2026-02-01T10:00:{n:02}Z"), "payload": payload});
    for (k, v) in top.as_object().unwrap() {
        e[k] = v.clone();
    }
    e
}
