//! `ds-rs work-order start|task-start|task-done` through the command line, on a throwaway home.
//!
//! The door logic is compared with Python in `ds-doors/tests/doors_parity.rs`; this checks the
//! surface: the flags, what is printed, the exit code, and that a refusal writes nothing.

use std::path::{Path, PathBuf};
use std::process::Output;

use rusqlite::Connection;
use serde_json::Value;

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap()
}

fn run(db: &Path, work: &Path, args: &[&str]) -> Output {
    ds_golden::hermetic::command(
        ds_golden::hermetic::input("DS_CLI_BIN")
            .map_or_else(|| PathBuf::from(env!("CARGO_BIN_EXE_ds-rs")), PathBuf::from),
    )
    .current_dir(work)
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

#[test]
fn a_work_order_is_authored_from_the_command_line() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("state").join("studio.db");
    std::fs::create_dir_all(db.parent().unwrap()).unwrap();
    let work = dir.path().join("work");
    std::fs::create_dir_all(&work).unwrap();
    seed(&db);
    let long = "A work order that is described at some length so that it reads like one.";
    let src = work.to_str().unwrap();

    let out = run(
        &db,
        &work,
        &[
            "create",
            "p1",
            "--milestone",
            "m1",
            "--title",
            "Authored",
            "--description",
            long,
            "--module-boundary",
            "core/gates",
            "--source-root",
            src,
        ],
    );
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let stdout = String::from_utf8_lossy(&out.stdout).into_owned();
    assert!(stdout.contains("Work order created:"), "{stdout}");
    let created = stdout.split("\n}\n").next().unwrap().to_string() + "\n}";
    let id = serde_json::from_str::<Value>(&created).unwrap()["work_order_id"]
        .as_str()
        .unwrap()
        .to_string();
    assert_eq!(
        status(&db, "business_work_orders", "work_order_id", &id),
        "created"
    );

    // A task nobody can check is refused, and files nothing.
    let out = run(
        &db,
        &work,
        &[
            "add-task",
            &id,
            "--title",
            "Unchecked",
            "--source-root",
            src,
        ],
    );
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(doc(&out)["error"], "admission refused to file this task");
    let tasks: i64 = Connection::open(&db)
        .unwrap()
        .query_row(
            "SELECT COUNT(*) FROM business_tasks WHERE work_order_id = ?",
            [&id],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(tasks, 0);

    let out = run(
        &db,
        &work,
        &[
            "add-task",
            &id,
            "--title",
            "Checked",
            "--acceptance",
            "SQL-CHECK: SELECT 1",
            "--source-root",
            src,
        ],
    );
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(doc(&out)["status"], "pending");

    // What the port does not carry is refused rather than guessed.
    let out = run(
        &db,
        &work,
        &[
            "create",
            "p1",
            "--milestone",
            "m1",
            "--title",
            "T",
            "--description",
            long,
            "--module-boundary",
            "core",
            "--type",
            "a_pack_type",
            "--source-root",
            src,
        ],
    );
    assert_eq!(out.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&out.stderr).contains("not ported"));
}

#[test]
fn a_work_order_closes_from_the_command_line_and_the_flags_it_does_not_carry_are_refused() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("state").join("studio.db");
    std::fs::create_dir_all(db.parent().unwrap()).unwrap();
    let work = dir.path().join("work");
    std::fs::create_dir_all(&work).unwrap();
    seed(&db);
    let conn = Connection::open(&db).unwrap();
    for sql in [
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, status, \
         created_at, description, work_order_type, updated_at) VALUES ('w2', 'p1', 'm1', 'second', \
         'pushed', '2020-01-01T00:00:00Z', 'a description that is long enough to pass the length floor ok', \
         'documentation', 'x')",
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, \
         status, created_at, updated_at, acceptance_criteria) VALUES ('c1', 'w2', 'p1', 'check', \
         'd', 'complete', 'x', 'x', 'SQL-CHECK: SELECT 1')",
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, \
         status, created_at, updated_at) VALUES ('c2', 'w2', 'p1', 'other', 'd', 'complete', 'x', 'x')",
    ] {
        conn.execute(sql, []).unwrap();
    }
    drop(conn);
    let source = work.to_str().unwrap();

    // Flags that waive a gate or run the review are refused, and the work order is as it was.
    for flag in [
        vec!["--force"],
        vec!["--skip-verify"],
        vec!["--owner-answer", "x"],
        vec!["--accept-structure", "a reason that is long enough"],
        vec!["--message", "done"],
    ] {
        let mut args = vec!["close", "w2", "--source-root", source];
        args.extend(&flag);
        let out = run(&db, &work, &args);
        assert_eq!(out.status.code(), Some(1), "{flag:?}");
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(
            stderr.contains(flag[0]) && stderr.contains("Python"),
            "{flag:?}: {stderr}"
        );
        assert_eq!(
            status(&db, "business_work_orders", "work_order_id", "w2"),
            "pushed"
        );
    }

    // A work order whose criteria carry a SQL-CHECK is the Python close's: who ran the check is
    // compared with who wrote the work there (rule `tests-run-by-a-different-agent`), and this
    // binary never runs inside a launched run. Declined, and the work order is as it was.
    let out = run(&db, &work, &["close", "w2", "--source-root", source]);
    assert_eq!(out.status.code(), Some(1));
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        stderr.contains("SQL-CHECK") && stderr.contains("Python"),
        "declined to Python: {stderr}"
    );
    assert_eq!(
        status(&db, "business_work_orders", "work_order_id", "w2"),
        "pushed"
    );

    // With no check of its own, the operator's attestation is what it closes on.
    let conn = Connection::open(&db).unwrap();
    for sql in [
        "UPDATE business_tasks SET acceptance_criteria = 'prose only' WHERE task_id = 'c1'",
        "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, content) \
         VALUES ('w2', 'review_verdict', '', \
         '{\"passed\": true, \"certification_basis\": \"operator_attested\"}')",
    ] {
        conn.execute(sql, []).unwrap();
    }
    drop(conn);
    let out = run(&db, &work, &["close", "w2", "--source-root", source]);
    assert_eq!(
        out.status.code(),
        Some(0),
        "{} {}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let closed = doc(&out);
    assert_eq!(closed["status"], "closed");
    assert_eq!(closed["next_work_order"]["work_order_id"], "w1");
    // The command name the next block tells the operator to run goes to standard error.
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(
        stderr.contains("Run: ds work-order start w1"),
        "next block on stderr: {stderr}"
    );
    assert_eq!(
        status(&db, "business_work_orders", "work_order_id", "w2"),
        "closed"
    );

    // Closed is terminal: a second close prints Python's phase refusal and exits 1.
    let out = run(&db, &work, &["close", "w2", "--source-root", source]);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(doc(&out)["phase_refused"], true);
}
