//! Parity between the Python `ProjectionEngine` and `ds_projections::Engine`.
//!
//! A scripted plan of canonical-event inserts, engine cycles and rebuilds runs through the
//! Python engine and the Rust port, each on its own head-schema database with foreign keys on and
//! a fixed clock per step. After every step the results the engine returned and every table the
//! engine or a projection writes are compared. Skipped, with a message, when no Python 3.11+ that
//! can import `core` is found; set `DS_PYTHON` to choose one.
//!
//! `projection_dead_letter.error_traceback` is not compared: Python stores a traceback, the port
//! stores the message again. It is checked to be set on both sides.

use std::path::{Path, PathBuf};
use std::process::Command;

use ds_projections::{builtin, Engine, Instant, Projection};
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

fn py(exe: &str, code: &str, args: &[&str], db: Option<&Path>) -> Result<String, String> {
    let mut cmd = Command::new(exe);
    cmd.current_dir(repo_root())
        .env("PYTHONPATH", repo_root())
        .env("DREAM_STUDIO_CREATE_AUTHORITY", "1")
        .env("PYTHONIOENCODING", "utf-8");
    if let Some(db) = db {
        cmd.env("DREAM_STUDIO_DB_PATH", db);
    }
    let out = cmd
        .args(["-c", code])
        .args(args)
        .output()
        .map_err(|e| e.to_string())?;
    if !out.status.success() {
        return Err(String::from_utf8_lossy(&out.stderr).into_owned());
    }
    Ok(String::from_utf8_lossy(&out.stdout).into_owned())
}

fn usable_python() -> Option<String> {
    let Some(exe) = python() else {
        eprintln!("skipped: no Python >= 3.11 on PATH (set DS_PYTHON)");
        return None;
    };
    match py(&exe, "import core.projections.framework", &[], None) {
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

/// Runs the plan with the Python engine and prints `{"results": [...], "snapshots": [...]}`.
const PY_RUN: &str = r#"
import datetime as d, json, sqlite3, sys
from core.projections import (framework_engine_dispatch, framework_engine_retry,
    framework_shared, work_order_projection, task_projection, milestone_projection,
    project_projection, client_projection, design_brief_projection)
from core.projections.framework import ProjectionEngine
CURRENT = [None]
class FakeDT(d.datetime):
    @classmethod
    def now(cls, tz=None):
        return d.datetime.fromisoformat(CURRENT[0])
for m in (framework_engine_dispatch, framework_engine_retry, framework_shared,
          work_order_projection, task_projection, milestone_projection,
          project_projection, client_projection, design_brief_projection):
    m.datetime = FakeDT
plan = json.load(open(sys.argv[1], encoding='utf-8'))
db = sys.argv[2]
tables = json.loads(sys.argv[3])
engine = ProjectionEngine(db_path=db)
for cls in (work_order_projection.WorkOrderProjection, task_projection.TaskProjection,
            milestone_projection.MilestoneProjection, project_projection.ProjectProjection,
            client_projection.ClientProjection, design_brief_projection.DesignBriefProjection):
    engine.register(cls())

def cell(v):
    if v is None: return "null"
    if isinstance(v, int): return "int:%d" % v
    if isinstance(v, float): return "real:%r" % v
    if isinstance(v, bytes): return "blob"
    return "text:" + v

def snapshot():
    conn = sqlite3.connect(db)
    out = {}
    for t, (cols, order) in tables.items():
        cur = conn.execute("SELECT %s FROM %s ORDER BY %s" % (cols, t, order))
        names = [c[0] for c in cur.description]
        out[t] = ["|".join("%s=%s" % (n, cell(v)) for n, v in zip(names, row)) for row in cur.fetchall()]
    conn.close()
    return out

def summarise(rs):
    return [{"name": r.projection_name, "events": r.events_processed, "rows": r.rows_written,
             "errors": r.errors} for r in rs]

results, snaps = [], []
for step in plan:
    CURRENT[0] = step["at"]
    op = step["op"]
    if op == "sql":
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA foreign_keys = ON")
        for sql, params in step["statements"]:
            conn.execute(sql, params)
        conn.commit(); conn.close()
        results.append(None)
    elif op == "cycle":
        results.append(summarise(engine.run_cycle(step.get("name"))))
    elif op == "rebuild":
        results.append(summarise([engine.rebuild(step["name"])]))
    elif op == "rebuild_all":
        results.append(summarise(engine.rebuild_all()))
    snaps.append(snapshot())
print(json.dumps({"results": results, "snapshots": snaps}))
"#;

/// Table, the columns selected, and a total order.
const TABLES: &[(&str, &str, &str)] = &[
    ("projection_state", "*", "projection_name"),
    ("projection_retry_queue", "*", "id"),
    (
        "projection_dead_letter",
        "id, event_id, event_source, projection_name, error_message, \
         error_traceback IS NOT NULL AS has_traceback, failed_at, retry_count, last_retry_at, status",
        "id",
    ),
    ("business_clients", "*", "client_id"),
    ("business_projects", "*", "project_id"),
    ("business_milestones", "*", "milestone_id"),
    ("business_work_orders", "*", "work_order_id"),
    ("work_order_dependencies", "*", "rowid"),
    ("business_tasks", "*", "task_id"),
    ("business_design_briefs", "*", "brief_id"),
];

fn snapshot(db: &Path) -> Value {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let mut out = serde_json::Map::new();
    for (table, cols, order) in TABLES {
        let mut stmt = conn
            .prepare(&format!("SELECT {cols} FROM {table} ORDER BY {order}"))
            .unwrap();
        let names: Vec<String> = stmt.column_names().iter().map(|s| s.to_string()).collect();
        let mut rows = stmt.query([]).unwrap();
        let mut lines = Vec::new();
        while let Some(row) = rows.next().unwrap() {
            let cells: Vec<String> = names
                .iter()
                .enumerate()
                .map(|(i, n)| {
                    let cell = match row.get_ref(i).unwrap() {
                        ValueRef::Null => "null".to_string(),
                        ValueRef::Integer(v) => format!("int:{v}"),
                        ValueRef::Real(f) => format!("real:{f:?}"),
                        ValueRef::Text(t) => format!("text:{}", String::from_utf8_lossy(t)),
                        ValueRef::Blob(_) => "blob".to_string(),
                    };
                    format!("{n}={cell}")
                })
                .collect();
            lines.push(json!(cells.join("|")));
        }
        out.insert((*table).to_string(), Value::Array(lines));
    }
    Value::Object(out)
}

fn tables_arg() -> String {
    let mut m = serde_json::Map::new();
    for (t, cols, order) in TABLES {
        m.insert((*t).into(), json!([cols, order]));
    }
    serde_json::to_string(&m).unwrap()
}

const T0: i64 = 1_893_456_000; // 2030-01-01T00:00:00Z

fn at(secs: i64, micros: u32) -> Instant {
    Instant::new(T0 + secs, micros)
}

/// An INSERT into `business_canonical_events`.
#[allow(clippy::too_many_arguments)]
fn event(
    id: &str,
    ty: &str,
    second: u32,
    trace: Value,
    payload: Value,
    project: Option<&str>,
    work_order: Option<&str>,
    task: Option<&str>,
) -> Value {
    json!([
        "INSERT INTO business_canonical_events (event_id, event_type, event_timestamp, trace, \
         payload, project_id, work_order_id, task_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            id,
            ty,
            format!("2026-03-01T10:00:{second:02}Z"),
            trace.to_string(),
            payload.to_string(),
            project,
            work_order,
            task
        ]
    ])
}

fn raw_event(
    id: &str,
    ty: &str,
    second: u32,
    trace: &str,
    payload: &str,
    project: Option<&str>,
) -> Value {
    json!([
        "INSERT INTO business_canonical_events (event_id, event_type, event_timestamp, trace, \
         payload, project_id) VALUES (?, ?, ?, ?, ?, ?)",
        [
            id,
            ty,
            format!("2026-03-01T10:00:{second:02}Z"),
            trace,
            payload,
            project
        ]
    ])
}

fn plan() -> Vec<(String, Value)> {
    let none = json!({});
    let mut steps: Vec<(Instant, Value)> = Vec::new();
    let mut sql = |when: Instant, statements: Vec<Value>| {
        steps.push((when, json!({"op": "sql", "statements": statements})));
    };
    sql(
        at(0, 0),
        vec![
            event(
                "e01",
                "client.created",
                1,
                none.clone(),
                json!({"client_id": "c-1", "name": "Acme"}),
                None,
                None,
                None,
            ),
            event(
                "e02",
                "project.created",
                2,
                none.clone(),
                json!({"name": "Alpha"}),
                Some("p-1"),
                None,
                None,
            ),
            event(
                "e03",
                "project.client_assigned",
                3,
                none.clone(),
                json!({"client_id": "c-1"}),
                Some("p-1"),
                None,
                None,
            ),
            // The client does not exist yet: the foreign key fails and the whole handle rolls back.
            event(
                "e04",
                "project.client_assigned",
                4,
                none.clone(),
                json!({"client_id": "c-late"}),
                Some("p-2"),
                None,
                None,
            ),
            event(
                "e05",
                "project.created",
                5,
                none.clone(),
                json!({"name": "Beta"}),
                Some("p-2"),
                None,
                None,
            ),
            event(
                "e06",
                "milestone.created",
                6,
                none.clone(),
                json!({"milestone_id": "ms-1", "title": "M1"}),
                Some("p-1"),
                None,
                None,
            ),
            event(
                "e07",
                "work_order.created",
                7,
                none.clone(),
                json!({"work_order_id": "w-1", "title": "W1"}),
                Some("p-1"),
                Some("w-1"),
                None,
            ),
            event(
                "e08",
                "task.created",
                8,
                none.clone(),
                json!({"task_id": "t-1", "title": "T1"}),
                Some("p-1"),
                Some("w-1"),
                Some("t-1"),
            ),
            event(
                "e09",
                "design_brief.created",
                9,
                json!({"brief_id": "b-1", "project_id": "p-1"}),
                none.clone(),
                None,
                None,
                None,
            ),
            event(
                "e10",
                "design_brief.updated",
                10,
                json!({"brief_id": "b-1", "project_id": "p-1"}),
                json!({"field": "purpose", "new_value": "ship"}),
                None,
                None,
                None,
            ),
            // A client that never appears: retried until it is dead-lettered.
            event(
                "e18",
                "project.client_assigned",
                5,
                none.clone(),
                json!({"client_id": "c-never"}),
                Some("p-2"),
                None,
                None,
            ),
            // The newest project event, and failing: the cursor never passes it, so it is
            // fetched again every cycle and queues a new retry row each time.
            event(
                "e19",
                "project.client_assigned",
                20,
                none.clone(),
                json!({"client_id": "c-never-2"}),
                Some("p-2"),
                None,
                None,
            ),
            // The last milestone event, for a project that is not registered: it fails and is
            // fetched again every cycle.
            event(
                "e11",
                "milestone.created",
                11,
                none.clone(),
                json!({"milestone_id": "ms-ghost", "title": "G"}),
                Some("ghost"),
                None,
                None,
            ),
            // An event type no projection consumes.
            event(
                "e12",
                "work_order.estimated",
                12,
                none.clone(),
                none.clone(),
                Some("p-1"),
                None,
                None,
            ),
            // A payload that is not JSON reads as {}; the client id then comes from project_id.
            raw_event(
                "e13",
                "client.created",
                13,
                "{}",
                "not json",
                Some("c-from-column"),
            ),
            // Two events with one timestamp.
            event(
                "e14",
                "project.deactivated",
                14,
                none.clone(),
                none.clone(),
                Some("p-1"),
                None,
                None,
            ),
            event(
                "e15",
                "project.activated",
                14,
                none.clone(),
                none.clone(),
                Some("p-1"),
                None,
                None,
            ),
        ],
    );
    let mut steps2: Vec<(Instant, Value)> = steps;
    let cycle = |name: Option<&str>| json!({"op": "cycle", "name": name});
    steps2.push((at(0, 0), cycle(None)));
    // Nothing is due yet; two new events arrive. The second shares the project cursor's
    // timestamp, so it is never fetched.
    steps2.push((
        at(0, 500_000),
        json!({"op": "sql", "statements": [
            event("e16", "client.created", 16, none.clone(), json!({"client_id": "c-late", "name": "Late"}), None, None, None),
            event("e17", "project.created", 14, none.clone(), json!({"name": "Skipped"}), Some("p-3"), None, None),
        ]}),
    ));
    steps2.push((at(0, 500_000), cycle(None)));
    // The retry of e04 is due and now succeeds, which moves the project cursor back to it.
    steps2.push((at(1, 0), cycle(None)));
    steps2.push((at(1, 0), cycle(Some("milestone_projection"))));
    steps2.push((at(5, 250_000), cycle(None)));
    steps2.push((at(13, 0), cycle(None)));
    // An event a retry row points at is deleted before its retry; the row is dropped. The
    // client cursor's event is deleted too, so the cursor no longer resolves to a timestamp
    // and the whole stream is fetched again.
    steps2.push((
        at(14, 0),
        json!({"op": "sql", "statements": [
            ["DELETE FROM business_canonical_events WHERE event_id IN ('e18', 'e16')", []],
        ]}),
    ));
    steps2.push((at(40, 0), cycle(Some("no_such_projection"))));
    // An operator settles every dead letter; a fresh failure of the same event opens a new row.
    steps2.push((
        at(41, 0),
        json!({"op": "sql", "statements": [
            ["UPDATE projection_dead_letter SET status = 'resolved'", []],
        ]}),
    ));
    steps2.push((at(100, 0), cycle(None)));
    steps2.push((
        at(200, 0),
        json!({"op": "rebuild", "name": "project_projection"}),
    ));
    steps2.push((at(201, 0), json!({"op": "rebuild_all"})));
    steps2.push((at(300, 0), cycle(None)));
    steps2
        .into_iter()
        .map(|(when, mut step)| {
            step["at"] = json!(when.isoformat());
            (when.isoformat(), step)
        })
        .collect()
}

fn apply_sql(conn: &Connection, statements: &[Value]) {
    for s in statements {
        let sql = s[0].as_str().unwrap();
        let params: Vec<Option<String>> = s[1]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().map(String::from))
            .collect();
        conn.execute(sql, rusqlite::params_from_iter(params))
            .unwrap();
    }
}

fn summarise(results: &[ds_projections::ProjectionResult]) -> Value {
    json!(results
        .iter()
        .map(
            |r| json!({"name": r.projection_name, "events": r.events_processed,
                        "rows": r.rows_written, "errors": r.errors})
        )
        .collect::<Vec<_>>())
}

fn instant_of(iso: &str) -> Instant {
    // The plan only uses whole seconds and a few microsecond values, all written by `at`.
    let date = iso.split('+').next().unwrap();
    let (stamp, frac) = date.split_once('.').unwrap_or((date, "0"));
    let (day, time) = stamp.split_once('T').unwrap();
    let ymd: Vec<i64> = day.split('-').map(|x| x.parse().unwrap()).collect();
    let hms: Vec<i64> = time.split(':').map(|x| x.parse().unwrap()).collect();
    // Only 2030-01-01 plus a few hundred seconds appears; days past the first are not used.
    assert_eq!(ymd, [2030, 1, 1]);
    let micros: u32 = format!("{frac:0<6}")[..6].parse().unwrap();
    Instant::new(T0 + hms[0] * 3600 + hms[1] * 60 + hms[2], micros)
}

#[test]
fn engine_matches_python() {
    let Some(exe) = usable_python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let (py_db, rs_db) = (dir.path().join("py.db"), dir.path().join("rs.db"));
    for db in [&py_db, &rs_db] {
        py(&exe, BOOTSTRAP, &[db.to_str().unwrap()], None).unwrap();
        let conn = Connection::open(db).unwrap();
        conn.execute_batch(
            "DELETE FROM business_clients;
             INSERT INTO business_clients (client_id, name, status, created_at, updated_at)
               VALUES ('c-seed', 'Seed', 'active', 't', 't');",
        )
        .unwrap();
    }
    let steps = plan();
    let plan_file = dir.path().join("plan.json");
    let plan_json: Vec<&Value> = steps.iter().map(|(_, s)| s).collect();
    std::fs::write(&plan_file, serde_json::to_vec(&plan_json).unwrap()).unwrap();
    let want: Value = serde_json::from_str(
        &py(
            &exe,
            PY_RUN,
            &[
                plan_file.to_str().unwrap(),
                py_db.to_str().unwrap(),
                &tables_arg(),
            ],
            Some(&py_db),
        )
        .unwrap(),
    )
    .unwrap();

    let conn = Connection::open(&rs_db).unwrap();
    conn.pragma_update(None, "foreign_keys", "ON").unwrap();
    let projections: Vec<Projection> = builtin();
    let engine = Engine::new(&conn, projections).unwrap();
    let (mut results, mut snaps) = (Vec::new(), Vec::new());
    for (iso, step) in &steps {
        let now = instant_of(iso);
        match step["op"].as_str().unwrap() {
            "sql" => {
                apply_sql(&conn, step["statements"].as_array().unwrap());
                results.push(Value::Null);
            }
            "cycle" => results.push(summarise(
                &engine.run_cycle_at(step["name"].as_str(), now).unwrap(),
            )),
            "rebuild" => results.push(summarise(&[engine
                .rebuild_at(step["name"].as_str().unwrap(), now)
                .unwrap()])),
            "rebuild_all" => {
                let all: Vec<_> = engine
                    .projections()
                    .iter()
                    .map(|p| engine.rebuild_at(p.name, now).unwrap())
                    .collect();
                results.push(summarise(&all));
            }
            other => panic!("unknown op {other}"),
        }
        snaps.push(snapshot(&rs_db));
    }
    drop(engine);
    drop(conn);

    for (i, (iso, step)) in steps.iter().enumerate() {
        assert_eq!(
            results[i], want["results"][i],
            "step {i} ({} at {iso}) returned different results",
            step["op"]
        );
        for (table, _, _) in TABLES {
            assert_eq!(
                snaps[i][table], want["snapshots"][i][table],
                "step {i} ({} at {iso}): {table} differs",
                step["op"]
            );
        }
    }
    // The scenario has to reach the paths it exists to cover.
    let last = &snaps[snaps.len() - 1];
    assert!(
        !last["projection_dead_letter"]
            .as_array()
            .unwrap()
            .is_empty(),
        "no event was dead-lettered"
    );
    assert!(
        last["business_projects"].as_array().unwrap().len() >= 2,
        "projects did not materialize"
    );
    let failures = results
        .iter()
        .flat_map(|r| r.as_array().into_iter().flatten())
        .filter(|r| !r["errors"].as_array().unwrap().is_empty())
        .count();
    assert!(failures >= 3, "only {failures} cycles reported a failure");
}

#[test]
fn declarations_match_python() {
    let Some(exe) = usable_python() else { return };
    let code = r#"
import json
from core.projections.work_order_projection import WorkOrderProjection as W
from core.projections.milestone_projection import MilestoneProjection as M
from core.projections.task_projection import TaskProjection as T
from core.projections.project_projection import ProjectProjection as P
from core.projections.client_projection import ClientProjection as C
from core.projections.design_brief_projection import DesignBriefProjection as D
print(json.dumps([{"name": c.name, "source": c.source_canonical, "types": c.consumed_event_types,
    "tables": c.target_tables, "max": c.retry_policy.max_retries,
    "base": c.retry_policy.base_delay_seconds, "factor": c.retry_policy.backoff_factor}
    for c in (W, T, M, P, C, D)]))
"#;
    let want: Vec<Value> = serde_json::from_str(&py(&exe, code, &[], None).unwrap()).unwrap();
    let got: Vec<Value> = builtin()
        .iter()
        .map(|p| {
            json!({"name": p.name, "source": "business", "types": p.consumed_event_types,
                   "tables": p.target_tables, "max": p.retry_policy.max_retries,
                   "base": p.retry_policy.base_delay_seconds,
                   "factor": p.retry_policy.backoff_factor})
        })
        .collect();
    assert_eq!(got, want);
    assert!(builtin()
        .iter()
        .all(|p| p.source == ds_projections::Source::Business));
}
