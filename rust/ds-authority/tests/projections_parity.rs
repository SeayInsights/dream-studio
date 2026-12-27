//! Parity between `MilestoneProjection` / `TaskProjection` (Python) and `ds_authority`.
//!
//! Same method as `parity.rs`: one scenario of canonical events per projection, the same
//! clock, two head-schema databases with foreign keys on and the same projects and work orders
//! seeded, every row and every return value compared. Skipped, with a message, when no
//! Python 3.11+ that can import `core` is found; set `DS_PYTHON` to choose one.

use std::path::{Path, PathBuf};
use std::process::Command;

use ds_authority::{milestone, task, AuthorityError};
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

fn usable_python() -> Option<String> {
    let Some(exe) = python() else {
        eprintln!("skipped: no Python >= 3.11 on PATH (set DS_PYTHON)");
        return None;
    };
    match py(
        &exe,
        "import core.projections.task_projection, core.projections.milestone_projection",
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

/// Projects and work orders both projections' foreign keys point at.
fn seed(db: &Path) {
    let conn = Connection::open(db).unwrap();
    conn.execute_batch(
        "INSERT INTO business_projects (project_id, name, status, created_at, updated_at, project_path) VALUES
           ('p-1', 'Dream Studio Clean', 'active', 't', 't', '/home/u/code/zzz-one'),
           ('p-2', 'Other Thing', 'active', 't', 't', '/home/u/code/Alpha_Project/'),
           ('p-3', '!!!', 'active', 't', 't', NULL);
         INSERT INTO business_work_orders (work_order_id, project_id, status, last_updated_at) VALUES
           ('w-1', 'p-1', 'created', 't'), ('w-2', 'p-2', 'created', 't'), ('w-orphan', 'ghost', 'created', 't');",
    )
    .unwrap();
}

fn dump(db: &Path, table: &str, order: &str) -> Vec<Vec<String>> {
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

type Apply = fn(&Connection, &Value, &str) -> ds_authority::Result<usize>;

fn run(exe: &str, class: &str, table: &str, key: &str, evs: &[Value], apply: Apply) {
    let dir = tempfile::tempdir().unwrap();
    let (py_db, rs_db) = (dir.path().join("py.db"), dir.path().join("rs.db"));
    for db in [&py_db, &rs_db] {
        py(exe, BOOTSTRAP, &[db.to_str().unwrap()]).unwrap();
        seed(db);
    }
    let file = dir.path().join("events.json");
    std::fs::write(&file, serde_json::to_vec(evs).unwrap()).unwrap();
    let clocks: Vec<String> = (0..evs.len()).map(clock).collect();
    let want: Vec<Value> = serde_json::from_str(
        &py(
            exe,
            PY_REPLAY,
            &[
                class,
                file.to_str().unwrap(),
                py_db.to_str().unwrap(),
                &serde_json::to_string(&clocks).unwrap(),
            ],
        )
        .unwrap(),
    )
    .unwrap();

    let conn = Connection::open(&rs_db).unwrap();
    conn.pragma_update(None, "foreign_keys", "ON").unwrap();
    let got: Vec<Value> = evs
        .iter()
        .enumerate()
        .map(|(i, e)| match apply(&conn, e, &clocks[i]) {
            Ok(n) => json!(n),
            Err(AuthorityError::Sqlite(_)) => json!("error:sqlite"),
            Err(other) => panic!("event {} unexpectedly refused: {other}", e["event_id"]),
        })
        .collect();
    drop(conn);

    assert_eq!(got, want, "per-event return values differ");
    assert_eq!(
        dump(&rs_db, table, key),
        dump(&py_db, table, key),
        "{table} differs"
    );
    let rows = dump(&py_db, table, key);
    assert!(
        rows.len() >= 5,
        "scenario produced only {} rows",
        rows.len()
    );
    assert!(
        want.iter().any(|v| v == &json!("error:sqlite")),
        "the scenario must include a rejected event"
    );
}

fn ev(id: &str, ty: &str, n: usize, top: Value, payload: Value) -> Value {
    let mut e = json!({"event_id": id, "event_type": ty,
                       "event_timestamp": format!("2026-02-01T10:00:{n:02}Z"), "payload": payload});
    for (k, v) in top.as_object().unwrap() {
        e[k] = v.clone();
    }
    e
}

#[test]
fn milestone_projection_matches_python() {
    let Some(exe) = usable_python() else { return };
    let m = |id: &str| json!({"milestone_id": id, "project_id": "p-1"});
    let evs = vec![
        ev(
            "m1",
            "milestone.created",
            1,
            m("ms-1"),
            json!({"title": "First", "description": "d", "status": "active", "order_index": 3}),
        ),
        ev("m2", "milestone.created", 2, m("ms-2"), json!({})),
        ev("m3", "milestone.completed", 3, m("ms-1"), json!({})),
        ev("m4", "milestone.deleted", 4, m("ms-2"), json!({})),
        // Out of order: completed before created, then created backfills the title.
        ev("m5", "milestone.completed", 5, m("ms-3"), json!({})),
        ev(
            "m6",
            "milestone.created",
            6,
            m("ms-3"),
            json!({"title": "Late", "description": "kept", "order_index": 9}),
        ),
        // A duplicate event id, a duplicate created, a falsy order index and status.
        ev("m1", "milestone.deleted", 7, m("ms-1"), json!({})),
        ev(
            "m8",
            "milestone.created",
            8,
            m("ms-1"),
            json!({"title": "Again"}),
        ),
        ev(
            "m9",
            "milestone.created",
            9,
            m("ms-4"),
            json!({"title": "Zero", "order_index": 0, "status": ""}),
        ),
        // Ids from the trace, and none at all.
        json!({"event_id": "m10", "event_type": "milestone.created", "event_timestamp": "2026-02-01T10:00:10Z",
               "project_id": "p-2", "trace": {"milestone_id": "ms-5"}, "payload": {"title": "Traced"}}),
        ev(
            "m11",
            "milestone.created",
            11,
            json!({}),
            json!({"title": "Nobody"}),
        ),
        // A project that is not registered: the foreign key refuses it.
        ev(
            "m12",
            "milestone.created",
            12,
            json!({"milestone_id": "ms-6", "project_id": "ghost"}),
            json!({"title": "Ghost"}),
        ),
        // An event type this projection does not handle.
        ev("m13", "milestone.renamed", 13, m("ms-1"), json!({})),
        ev(
            "m14",
            "milestone.created",
            14,
            m("ms-7"),
            json!({"title": "café 日本", "order_index": 2}),
        ),
    ];
    run(
        &exe,
        "core.projections.milestone_projection:MilestoneProjection",
        "business_milestones",
        "milestone_id",
        &evs,
        milestone::apply_event_at,
    );
}

#[test]
fn task_projection_matches_python() {
    let Some(exe) = usable_python() else { return };
    let t =
        |id: &str, wo: &str, p: &str| json!({"task_id": id, "work_order_id": wo, "project_id": p});
    let evs = vec![
        ev(
            "t1",
            "task.created",
            1,
            t("tk-1", "w-1", "p-1"),
            json!({"title": "One", "description": "d", "acceptance_criteria": "TEST-CHECK: x"}),
        ),
        ev("t2", "task.started", 2, t("tk-1", "w-1", "p-1"), json!({})),
        ev(
            "t3",
            "task.completed",
            3,
            t("tk-1", "w-1", "p-1"),
            json!({}),
        ),
        // A late started must not reopen a finished task.
        ev("t4", "task.started", 4, t("tk-1", "w-1", "p-1"), json!({})),
        ev("t5", "task.created", 5, t("tk-2", "w-1", "p-1"), json!({})),
        ev(
            "t6",
            "task.cancelled",
            6,
            t("tk-2", "w-1", "p-1"),
            json!({}),
        ),
        ev("t7", "task.started", 7, t("tk-2", "w-1", "p-1"), json!({})),
        ev(
            "t8",
            "task.created",
            8,
            t("tk-3", "w-1", "p-1"),
            json!({"title": "Three"}),
        ),
        ev("t9", "task.deleted", 9, t("tk-3", "w-1", "p-1"), json!({})),
        // Out of order: started before created; created backfills the skeleton title.
        ev(
            "t10",
            "task.started",
            10,
            t("tk-4", "w-2", "p-2"),
            json!({}),
        ),
        ev(
            "t11",
            "task.created",
            11,
            t("tk-4", "w-2", "p-2"),
            json!({"title": "Four", "description": "dd"}),
        ),
        // Project keys: a name, a slug, a path basename, a work order's own project, an unknown key.
        ev(
            "t12",
            "task.created",
            12,
            t("tk-5", "w-2", "Dream Studio Clean"),
            json!({"title": "ByName"}),
        ),
        ev(
            "t13",
            "task.created",
            13,
            t("tk-6", "w-2", "dream-studio-clean"),
            json!({"title": "BySlug"}),
        ),
        ev(
            "t14",
            "task.created",
            14,
            t("tk-7", "w-1", "alpha project"),
            json!({"title": "ByBasenameSlug"}),
        ),
        ev(
            "t14b",
            "task.created",
            14,
            t("tk-7b", "w-1", "Alpha_Project"),
            json!({"title": "ByBasename"}),
        ),
        ev(
            "t14c",
            "task.created",
            14,
            t("tk-7c", "w-2", "zzz-one"),
            json!({"title": "ByBasenameOfOther"}),
        ),
        ev(
            "t15",
            "task.created",
            15,
            t("tk-8", "w-1", "unknown-key"),
            json!({"title": "ByWorkOrder"}),
        ),
        ev(
            "t16",
            "task.created",
            16,
            t("tk-9", "w-orphan", "unknown-key"),
            json!({"title": "Unresolvable"}),
        ),
        ev(
            "t17",
            "task.created",
            17,
            t("tk-10", "w-1", "  "),
            json!({"title": "Blank"}),
        ),
        // Corrections: each field, an empty one, a non-string, nothing.
        ev(
            "t18",
            "task.ac_repointed",
            18,
            t("tk-1", "w-1", "p-1"),
            json!({"acceptance_criteria": "TEST-CHECK: y"}),
        ),
        ev(
            "t19",
            "task.ac_repointed",
            19,
            t("tk-1", "w-1", "p-1"),
            json!({"title": "One!", "description": "d2"}),
        ),
        ev(
            "t20",
            "task.ac_repointed",
            20,
            t("tk-1", "w-1", "p-1"),
            json!({"title": "  "}),
        ),
        ev(
            "t21",
            "task.ac_repointed",
            21,
            t("tk-1", "w-1", "p-1"),
            json!({"title": 5}),
        ),
        ev(
            "t22",
            "task.ac_repointed",
            22,
            t("tk-1", "w-1", "p-1"),
            json!({}),
        ),
        // Duplicates, an id from the trace, none at all, no work order, an unhandled type.
        ev("t1", "task.deleted", 23, t("tk-1", "w-1", "p-1"), json!({})),
        json!({"event_id": "t24", "event_type": "task.created", "event_timestamp": "2026-02-01T10:00:24Z",
               "trace": {"task_id": "tk-11", "work_order_id": "w-2", "project_id": "p-2"}, "payload": {"title": "Traced"}}),
        ev(
            "t25",
            "task.created",
            25,
            json!({}),
            json!({"title": "Nobody"}),
        ),
        ev(
            "t26",
            "task.created",
            26,
            json!({"task_id": "tk-12", "project_id": "p-1"}),
            json!({"title": "NoWorkOrder"}),
        ),
        ev(
            "t27",
            "task.renamed",
            27,
            t("tk-1", "w-1", "p-1"),
            json!({}),
        ),
        ev(
            "t28",
            "task.created",
            28,
            t("tk-13", "w-1", "p-1"),
            json!({"title": "café 日本"}),
        ),
    ];
    run(
        &exe,
        "core.projections.task_projection:TaskProjection",
        "business_tasks",
        "task_id",
        &evs,
        task::apply_event_at,
    );
}
