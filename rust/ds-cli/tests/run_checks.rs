//! `ds-rs work-order run-checks` through the command line, with no Python: the commands the
//! checks run are `ds-rs` itself.

use std::path::{Path, PathBuf};
use std::process::Output;

use rusqlite::{params, Connection};
use serde_json::Value;

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap()
}

fn binary() -> PathBuf {
    ds_golden::hermetic::input("DS_CLI_BIN")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(env!("CARGO_BIN_EXE_ds-rs")))
}

fn run(args: &[&str]) -> Output {
    ds_golden::hermetic::command(binary())
        .current_dir(repo_root())
        .args(args)
        .output()
        .unwrap()
}

/// The binary as a `cmd:` target spells a path: forward slashes, quoted.
fn quoted(p: &Path) -> String {
    format!("\"{}\"", p.to_str().unwrap().replace('\\', "/"))
}

fn authority(dir: &Path, tasks: &[(&str, String)]) -> PathBuf {
    let db = dir.join("studio.db");
    let migrations = repo_root().join("core/event_store/migrations");
    ds_store::bootstrap_database(&db, &migrations, None).unwrap();
    let conn = Connection::open(&db).unwrap();
    conn.pragma_update(None, "foreign_keys", "OFF").unwrap();
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, title, status, \
         created_at, work_order_type) VALUES ('wo', 'p', 't', 'in_progress', \
         '2026-12-01T10:00:00+00:00', 'infrastructure')",
        [],
    )
    .unwrap();
    for (i, (title, ac)) in tasks.iter().enumerate() {
        let stamp = format!("2026-12-01T00:00:{i:02}Z");
        conn.execute(
            "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, \
             status, created_at, updated_at, acceptance_criteria) \
             VALUES (?, 'wo', 'p', ?, 'd', 'pending', ?, ?, ?)",
            params![format!("t{i}"), title, stamp, stamp, ac],
        )
        .unwrap();
    }
    db
}

fn json(out: &Output) -> Value {
    assert!(
        out.status.success(),
        "ds-rs failed: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).unwrap()
}

#[test]
fn it_executes_checks_and_prints_the_results_and_writes_nothing() {
    let dir = tempfile::tempdir().unwrap();
    let me = quoted(&binary());
    let db = authority(
        dir.path(),
        &[
            (
                "runs",
                format!("TEST-CHECK: cmd: {me} --version\nSQL-CHECK: SELECT 1"),
            ),
            (
                "breaks",
                format!(
                    "TEST-CHECK: cmd: {me} db schema-version --db {}",
                    quoted(&dir.path().join("no.db"))
                ),
            ),
        ],
    );
    let before = std::fs::read(&db).unwrap();
    let out = run(&[
        "work-order",
        "run-checks",
        "--db",
        db.to_str().unwrap(),
        "--project-root",
        dir.path().to_str().unwrap(),
        "wo",
    ]);
    let doc = json(&out);
    let runs = &doc["checks"]["runs"];
    assert_eq!(runs[0]["passed"], true);
    assert_eq!(runs[0]["executed"], true);
    assert!(runs[0]["result"].as_str().unwrap().contains("ds-rs"));
    assert_eq!(runs[1]["passed"], true);
    assert_eq!(doc["checks"]["breaks"][0]["passed"], false);
    assert_eq!(
        doc["checks"]["breaks"][0]["error"],
        "TEST-CHECK command exited with code 1"
    );
    assert_eq!(
        std::fs::read(&db).unwrap(),
        before,
        "the authority is untouched"
    );
}

#[test]
fn a_gate_verdict_is_printed_when_asked_for() {
    let dir = tempfile::tempdir().unwrap();
    let me = quoted(&binary());
    let good = authority(
        dir.path(),
        &[("a", format!("TEST-CHECK: cmd: {me} --version"))],
    );
    let args = |gate: &'static str, db: &Path| {
        run(&[
            "work-order",
            "run-checks",
            "--db",
            db.to_str().unwrap(),
            "--gate",
            gate,
            "wo",
        ])
    };
    let ac = json(&args("executable_ac", &good));
    assert_eq!(ac["passed"], true);
    assert_eq!(ac["test_checks_executed"], 1);
    let all = json(&args("all_tests_pass", &good));
    assert_eq!(all["passed"], true);

    let other = tempfile::tempdir().unwrap();
    let bad = authority(
        other.path(),
        &[("a", "SQL-CHECK: SELECT 1 WHERE 1 = 0".to_string())],
    );
    let ac = json(&args("executable_ac", &bad));
    assert_eq!(ac["passed"], false);
    assert_eq!(
        ac["failures"][0],
        "executable_ac: SQL-CHECK 'SELECT 1 WHERE 1 = 0' FAILED \u{2014} SQL-CHECK returned no rows \u{2014} condition false"
    );
    let all = json(&args("all_tests_pass", &bad));
    assert_eq!(all["passed"], false);
    assert!(all["reason"]
        .as_str()
        .unwrap()
        .starts_with("all_tests_pass: UNVERIFIED"));
}

#[test]
fn a_check_that_never_ends_is_killed_at_the_limit() {
    let dir = tempfile::tempdir().unwrap();
    // This test binary, asked to run the ignored `sleeper` below: a portable command that does
    // not end on its own.
    let me = quoted(&std::env::current_exe().unwrap());
    let db = authority(
        dir.path(),
        &[(
            "hang",
            format!("TEST-CHECK: cmd: {me} sleeper --exact --ignored --nocapture"),
        )],
    );
    let started = std::time::Instant::now();
    let doc = json(&run(&[
        "work-order",
        "run-checks",
        "--db",
        db.to_str().unwrap(),
        "--timeout",
        "2",
        "wo",
    ]));
    assert!(started.elapsed().as_secs() < 30);
    let check = &doc["checks"]["hang"][0];
    assert_eq!(check["error"], "TEST-CHECK timed out after 2s");
    assert_eq!(check["executed"], false);
}

/// Only ever run as the child of the test above.
#[test]
#[ignore]
fn sleeper() {
    std::thread::sleep(std::time::Duration::from_secs(600));
}
