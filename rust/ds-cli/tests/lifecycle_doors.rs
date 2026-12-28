//! `ds-rs work-order start|task-start|task-done` through the command line, on a throwaway home.
//!
//! The door logic is compared with Python in `ds-doors/tests/doors_parity.rs`; this checks the
//! surface: the flags, what is printed, the exit code, and that a refusal writes nothing.

use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use rusqlite::Connection;
use serde_json::Value;

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap()
}

fn run(db: &Path, work: &Path, args: &[&str]) -> Output {
    Command::new(
        std::env::var_os("DS_CLI_BIN")
            .map_or_else(|| PathBuf::from(env!("CARGO_BIN_EXE_ds-rs")), PathBuf::from),
    )
    .current_dir(work)
    .env_remove("DREAM_STUDIO_DB_PATH")
    .env_remove("DREAM_STUDIO_HOME")
    .env_remove("DS_SPOOL_ROOT")
    .env_remove("CLAUDE_CODE")
    .args(["work-order"])
    .args(args)
    .args(["--db", db.to_str().unwrap()])
    .output()
    .unwrap()
}

fn seed(db: &Path) {
    ds_store::bootstrap_database(db, &repo_root().join("core/event_store/migrations"), None)
        .unwrap();
    let conn = Connection::open(db).unwrap();
    for sql in [
        "INSERT INTO business_projects (project_id, name, description, status, created_at, \
         updated_at) VALUES ('p1', 'P', 'd', 'active', '2029-12-01T00:00:00+00:00', 'x')",
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, status, \
         created_at, updated_at, order_index) VALUES ('m1', 'p1', 't', 'd', 'pending', 'x', 'x', 1)",
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, status, \
         created_at, description, work_order_type, updated_at) VALUES ('w1', 'p1', 'm1', 'title', \
         'created', 'x', 'a description that is long enough to pass the length floor ok', \
         'infrastructure', 'x')",
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, \
         status, created_at, updated_at) VALUES ('t1', 'w1', 'p1', 'one', 'd', 'pending', 'x', 'x')",
    ] {
        conn.execute(sql, []).unwrap();
    }
}

fn status(db: &Path, table: &str, key: &str, id: &str) -> String {
    Connection::open(db)
        .unwrap()
        .query_row(
            &format!("SELECT status FROM {table} WHERE {key} = ?"),
            [id],
            |r| r.get(0),
        )
        .unwrap()
}

fn doc(out: &Output) -> Value {
    serde_json::from_slice(&out.stdout).unwrap_or_else(|e| {
        panic!(
            "{e}: stdout {:?} stderr {:?}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        )
    })
}

#[test]
fn a_work_order_runs_from_start_to_its_last_task() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("state").join("studio.db");
    std::fs::create_dir_all(db.parent().unwrap()).unwrap();
    let work = dir.path().join("work");
    std::fs::create_dir_all(&work).unwrap();
    seed(&db);

    let out = run(
        &db,
        &work,
        &["start", "w1", "--source-root", work.to_str().unwrap()],
    );
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(doc(&out)["ok"], true);
    assert_eq!(
        status(&db, "business_work_orders", "work_order_id", "w1"),
        "in_progress"
    );

    let out = run(&db, &work, &["task-start", "w1", "t1"]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(
        status(&db, "business_tasks", "task_id", "t1"),
        "in_progress"
    );

    let out = run(
        &db,
        &work,
        &[
            "task-done",
            "w1",
            "t1",
            "--source-root",
            work.to_str().unwrap(),
        ],
    );
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(doc(&out)["status"], "complete");
    assert_eq!(status(&db, "business_tasks", "task_id", "t1"), "complete");

    // The spool, not just the rows, got the events.
    let events = dir.path().join("events");
    assert!(
        events.is_dir(),
        "the spool lives beside the state directory"
    );
}

#[test]
fn a_door_that_refuses_exits_non_zero_and_a_missing_work_order_prints_why() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("state").join("studio.db");
    std::fs::create_dir_all(db.parent().unwrap()).unwrap();
    let work = dir.path().join("work");
    std::fs::create_dir_all(&work).unwrap();
    seed(&db);

    let out = run(
        &db,
        &work,
        &["start", "nope", "--source-root", work.to_str().unwrap()],
    );
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(doc(&out)["ok"], false);

    // The bound start is not ported: refused, and the work order is as it was.
    let out = run(
        &db,
        &work,
        &[
            "start",
            "w1",
            "--source-root",
            work.to_str().unwrap(),
            "--checkout",
            work.to_str().unwrap(),
        ],
    );
    assert_eq!(out.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&out.stderr).contains("checkout"));
    assert_eq!(
        status(&db, "business_work_orders", "work_order_id", "w1"),
        "created"
    );
}
