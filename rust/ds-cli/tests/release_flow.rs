//! A verified-run style flow through the binary that ships, with no Python anywhere: migrate an
//! authority, spool the events that make a work order and its tasks, ingest, project, read the
//! events back, then ask the gates about it and execute its checks.
//!
//! `DS_CLI_BIN` points the test at another binary; CI sets it to the stripped release build, so
//! the artifact that would ship is the one exercised. Every command runs with an environment
//! that has no interpreter on its `PATH` and no `DS_PYTHON`, so a code path that quietly needs
//! Python (a bare pytest target is the one place the checks would reach for it) fails here
//! instead of on a machine that has none.

use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use serde_json::{json, Value};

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

/// The environment a machine with only this binary has: no `PATH` entry, no interpreter variable.
/// (`SYSTEMROOT` stays on Windows, where the loader needs it.)
fn bare_command(args: &[&str]) -> Command {
    let mut c = ds_golden::hermetic::command(binary());
    c.current_dir(repo_root()).args(args).env_clear();
    for keep in ["SYSTEMROOT", "SystemRoot", "TEMP", "TMP", "TMPDIR"] {
        if let Some(v) = std::env::var_os(keep) {
            c.env(keep, v);
        }
    }
    c
}

fn run(args: &[&str]) -> Output {
    bare_command(args).output().unwrap()
}

fn ok(args: &[&str]) -> Value {
    let out = run(args);
    assert!(
        out.status.success(),
        "ds-rs {args:?} failed: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).unwrap_or_else(|e| {
        panic!(
            "ds-rs {args:?} printed no JSON ({e}): {}",
            String::from_utf8_lossy(&out.stdout)
        )
    })
}

fn path(p: &Path) -> &str {
    p.to_str().unwrap()
}

/// The binary as a `cmd:` target spells a path: forward slashes, quoted.
fn quoted(p: &Path) -> String {
    format!("\"{}\"", p.to_str().unwrap().replace('\\', "/"))
}

fn spool(root: &Path, dir: &Path, n: usize, envelope: Value) {
    let file = dir.join(format!("event-{n:02}.json"));
    std::fs::write(&file, envelope.to_string()).unwrap();
    ok(&["spool", "write", "--root", path(root), path(&file)]);
}

/// An envelope as the writers emit it: the ids a projection keys on travel in `trace`.
fn event(ty: &str, second: u32, work_order: &str, task: Option<&str>, payload: Value) -> Value {
    let mut trace = json!({"project_id": "proj-e2e"});
    if !work_order.is_empty() {
        trace["work_order_id"] = json!(work_order);
    }
    if let Some(t) = task {
        trace["task_id"] = json!(t);
    }
    json!({
        "event_type": ty,
        "timestamp": format!("2026-12-01T10:00:{second:02}Z"),
        "trace": trace,
        "payload": payload,
    })
}

#[test]
fn the_release_profile_that_ships_is_stripped_and_optimised() {
    let manifest = std::fs::read_to_string(repo_root().join("rust/Cargo.toml")).unwrap();
    let release = manifest
        .split("[profile.release]")
        .nth(1)
        .expect("the workspace declares a release profile");
    for setting in ["strip = true", "lto = \"fat\""] {
        assert!(
            release.contains(setting),
            "the release profile lost `{setting}`"
        );
    }
}

#[test]
fn a_verified_run_style_flow_runs_end_to_end_with_no_python() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("studio.db");
    let spool_root = dir.path().join("spool");
    let migrations = repo_root().join("core/event_store/migrations");
    let me = quoted(&binary());

    // 1. An authority, from the shipped migrations.
    let migrated = ok(&[
        "db",
        "migrate",
        "--db",
        path(&db),
        "--migrations",
        path(&migrations),
    ]);
    assert!(migrated["schema_version"].as_i64().unwrap() >= 160);

    // 2. The events a verified run's work order is made of. The project and the order come first
    //    and are projected before the tasks: a task row refers to both, and a task projected in
    //    the same pass as its project would wait in the retry queue for a second.
    let passing = format!("TEST-CHECK: cmd: {me} --version");
    let query = "SQL-CHECK: SELECT COUNT(*) >= 1 FROM business_work_orders".to_string();
    let setup = [
        event(
            "project.created",
            1,
            "",
            None,
            json!({"name": "End to end"}),
        ),
        event(
            "work_order.created",
            2,
            "wo-e2e",
            None,
            json!({"title": "End to end", "type": "infrastructure", "status": "created",
                   "description": "a flow with no Python"}),
        ),
        event(
            "work_order.started",
            3,
            "wo-e2e",
            None,
            json!({"project_id": "proj-e2e", "title": "End to end", "type": "infrastructure",
                   "work_order_id": "wo-e2e"}),
        ),
    ];
    // Two tasks whose acceptance criteria are executable (a command and a query), both completed.
    let tasks = [
        event(
            "task.created",
            4,
            "wo-e2e",
            Some("t-cmd"),
            json!({"title": "the binary answers", "description": "d", "acceptance_criteria": passing}),
        ),
        event(
            "task.created",
            5,
            "wo-e2e",
            Some("t-sql"),
            json!({"title": "the authority has the order", "description": "d", "acceptance_criteria": query}),
        ),
        event("task.completed", 6, "wo-e2e", Some("t-cmd"), json!({})),
        event("task.completed", 7, "wo-e2e", Some("t-sql"), json!({})),
    ];

    // 3. Spool, ingest, project.
    let mut n = 0;
    for batch in [&setup[..], &tasks[..]] {
        for e in batch {
            spool(&spool_root, dir.path(), n, e.clone());
            n += 1;
        }
        let ingested = ok(&[
            "spool",
            "ingest",
            "--root",
            path(&spool_root),
            "--db",
            path(&db),
        ]);
        assert_eq!(
            (ingested["processed"].as_u64(), ingested["failed"].as_u64()),
            (Some(batch.len() as u64), Some(0)),
            "{ingested}"
        );
        let projected = ok(&["projections", "run", "--db", path(&db)]);
        let errors: Vec<&Value> = projected
            .as_array()
            .unwrap()
            .iter()
            .flat_map(|r| r["errors"].as_array().unwrap())
            .collect();
        assert!(errors.is_empty(), "{projected}");
    }

    // 4. Query: the events are there, and the projection built the order and its tasks.
    let found = ok(&[
        "events",
        "query",
        "--db",
        path(&db),
        "--type",
        "work_order.%",
    ]);
    assert_eq!(found.as_array().unwrap().len(), 2, "{found}");
    let tasks_found = ok(&["events", "query", "--db", path(&db), "--type", "task.%"]);
    assert_eq!(tasks_found.as_array().unwrap().len(), 4, "{tasks_found}");

    // 5. Gates: every task is done, so `tasks_done` finds nothing; the preview does not run the
    //    checks and says so.
    let open = ok(&["work-order", "tasks-done", "--db", path(&db), "wo-e2e"]);
    assert_eq!(open["failures"], json!([]), "{open}");
    let preview = ok(&["work-order", "gates", "--db", path(&db), "wo-e2e"]);
    assert_eq!(preview["ok"], true, "{preview}");
    assert_eq!(preview["checks_run"], false, "{preview}");
    let executable = preview["gates"]
        .as_array()
        .unwrap()
        .iter()
        .find(|g| g["gate"] == "executable_ac")
        .expect("the preview names the executable_ac gate");
    assert_eq!(executable["status"], "not_run", "{preview}");

    // 6. Run the checks: both pass, and the authority is not written to.
    let before = std::fs::read(&db).unwrap();
    let executed = ok(&[
        "work-order",
        "run-checks",
        "--db",
        path(&db),
        "--project-root",
        path(dir.path()),
        "wo-e2e",
    ]);
    let checks = executed["checks"].as_object().unwrap();
    assert_eq!(checks.len(), 2, "{executed}");
    for (title, results) in checks {
        let result = &results[0];
        assert_eq!(result["passed"], true, "{title}: {executed}");
        if result["kind"] == "TEST-CHECK" {
            assert_eq!(result["executed"], true, "{title}: {executed}");
            assert_eq!(result["exit_code"], 0, "{title}: {executed}");
        }
    }
    assert_eq!(
        std::fs::read(&db).unwrap(),
        before,
        "run-checks wrote to the authority"
    );
    let gate = ok(&[
        "work-order",
        "run-checks",
        "--db",
        path(&db),
        "--gate",
        "executable_ac",
        "wo-e2e",
    ]);
    assert_eq!(gate["passed"], true, "{gate}");
    assert_eq!(gate["test_checks_executed"], 1, "{gate}");

    // 7. A work order whose check fails is reported as failing, not skipped: the same binary,
    //    a command that exits non-zero.
    spool(
        &spool_root,
        dir.path(),
        20,
        event(
            "work_order.created",
            10,
            "wo-bad",
            None,
            json!({"title": "Failing", "type": "infrastructure", "status": "created",
                   "description": "d"}),
        ),
    );
    spool(
        &spool_root,
        dir.path(),
        21,
        event(
            "task.created",
            11,
            "wo-bad",
            Some("t-bad"),
            json!({"title": "fails", "description": "d",
                   "acceptance_criteria": format!("TEST-CHECK: cmd: {me} db schema-version --db {}",
                       quoted(&dir.path().join("absent.db")))}),
        ),
    );
    ok(&[
        "spool",
        "ingest",
        "--root",
        path(&spool_root),
        "--db",
        path(&db),
    ]);
    ok(&["projections", "run", "--db", path(&db)]);
    let bad = ok(&[
        "work-order",
        "run-checks",
        "--db",
        path(&db),
        "--gate",
        "executable_ac",
        "wo-bad",
    ]);
    assert_eq!(bad["passed"], false, "{bad}");
    assert!(
        bad["failures"][0]
            .as_str()
            .unwrap()
            .contains("exited with code 1"),
        "{bad}"
    );
}
