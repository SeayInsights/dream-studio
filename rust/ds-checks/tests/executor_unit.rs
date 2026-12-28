//! What the port does that no Python run can say: its own refusals and the platform wording of
//! an operating-system error. No Python is needed; the runnable command is this test binary.

mod common;

use std::path::Path;

use common::cmd_python;
use ds_checks::executor::{spawn_error_text, test_check_failure_reason, SpawnError};
use ds_checks::{cmd_argv, run_sql_check, run_test_check, CmdForm, Options};
use serde_json::Value;

fn this_binary() -> String {
    cmd_python(std::env::current_exe().unwrap().to_str().unwrap())
}

fn opts() -> Options {
    Options {
        python: "python-that-must-not-be-used".into(),
        timeout: std::time::Duration::from_secs(60),
    }
}

#[test]
fn a_command_runs_in_the_project_root_and_its_exit_code_is_the_verdict() {
    let root = tempfile::tempdir().unwrap();
    let ran = run_test_check(
        &format!("cmd: {} --list", this_binary()),
        Some(root.path()),
        &opts(),
    );
    assert_eq!(ran["passed"], true);
    assert_eq!(ran["executed"], true);
    assert_eq!(ran["exit_code"], 0);
    assert!(ran["result"].as_str().unwrap().contains(": test"));

    let failed = run_test_check(
        &format!("cmd: {} --no-such-flag", this_binary()),
        Some(root.path()),
        &opts(),
    );
    assert_eq!(failed["passed"], false);
    assert_eq!(failed["executed"], true);
    assert_ne!(failed["exit_code"], 0);
    assert!(failed["error"]
        .as_str()
        .unwrap()
        .starts_with("TEST-CHECK command exited with code "));
    assert_eq!(failed["unaddressed"], false);
}

#[test]
fn a_project_that_declares_standards_is_refused_a_bare_target_and_never_run_with_pytest() {
    let root = tempfile::tempdir().unwrap();
    std::fs::create_dir_all(root.path().join(".dream-studio")).unwrap();
    std::fs::write(
        root.path().join(".dream-studio/standards.yml"),
        "test: npm test\n",
    )
    .unwrap();
    let bare = run_test_check("tests/test_x.py::test_y", Some(root.path()), &opts());
    assert_eq!(bare["passed"], false);
    assert_eq!(bare["executed"], false);
    assert!(bare["error"].as_str().unwrap().starts_with(
        "TEST-CHECK could not run: this project declares .dream-studio/standards.yml"
    ));
    assert!(bare.get("not_executed_reason").is_some());
    assert!(bare.get("exit_code").is_none(), "nothing was started");

    // The `cmd:` form names its own command and is unaffected, as in Python.
    let cmd = run_test_check(
        &format!("cmd: {} --list", this_binary()),
        Some(root.path()),
        &opts(),
    );
    assert_eq!(cmd["passed"], true);
}

#[test]
fn a_missing_command_or_directory_is_reported_and_not_executed() {
    let root = tempfile::tempdir().unwrap();
    let missing = run_test_check(
        "cmd: no-such-command-for-ds-checks",
        Some(root.path()),
        &opts(),
    );
    assert_eq!(missing["passed"], false);
    assert_eq!(missing["executed"], false);
    assert!(missing["error"]
        .as_str()
        .unwrap()
        .starts_with("TEST-CHECK command not found (cwd="));
    assert_eq!(
        missing["not_executed_reason"],
        "the command does not exist here"
    );

    let nowhere = root.path().join("not-a-directory");
    let bad_dir = run_test_check(
        &format!("cmd: {} --list", this_binary()),
        Some(&nowhere),
        &opts(),
    );
    assert_eq!(bad_dir["passed"], false);
    assert_eq!(bad_dir["executed"], false);
    let error = bad_dir["error"].as_str().unwrap();
    if cfg!(windows) {
        // Python: NotADirectoryError, so the generic branch.
        assert_eq!(error, "[WinError 267] The directory name is invalid");
        assert_eq!(
            bad_dir["not_executed_reason"],
            "NotADirectoryError before the check produced a verdict"
        );
    } else {
        // Python: FileNotFoundError naming the directory.
        assert!(
            error.starts_with("TEST-CHECK command not found (cwd="),
            "{error}"
        );
        assert!(
            error.contains("[Errno 2] No such file or directory: "),
            "{error}"
        );
    }
}

#[test]
fn the_operating_system_wording_is_pythons_on_each_platform() {
    assert_eq!(
        spawn_error_text(true, "x", None),
        SpawnError::NotFound("[WinError 2] The system cannot find the file specified".into())
    );
    assert_eq!(
        spawn_error_text(true, "x", Some("C:\\nope")),
        SpawnError::Other(
            "[WinError 267] The directory name is invalid".into(),
            "NotADirectoryError"
        )
    );
    assert_eq!(
        spawn_error_text(false, "no-such", None),
        SpawnError::NotFound("[Errno 2] No such file or directory: 'no-such'".into())
    );
    assert_eq!(
        spawn_error_text(false, "x", Some("/nope/dir")),
        SpawnError::NotFound("[Errno 2] No such file or directory: '/nope/dir'".into())
    );
}

#[test]
fn the_exit_code_wording_is_pythons() {
    assert_eq!(
        test_check_failure_reason(1, true),
        "TEST-CHECK failed: tests ran and FAILED (exit 1)"
    );
    assert_eq!(
        test_check_failure_reason(9, true),
        "TEST-CHECK exited with code 9"
    );
    assert_eq!(
        test_check_failure_reason(9, false),
        "TEST-CHECK command exited with code 9"
    );
    assert!(test_check_failure_reason(5, true)
        .starts_with("TEST-CHECK could not run: NO TESTS COLLECTED"));
    // A cmd: target that exits 4 or 5 says nothing about pytest.
    assert_eq!(
        test_check_failure_reason(4, false),
        "TEST-CHECK command exited with code 4"
    );
}

#[test]
fn cmd_targets_are_recognised_as_python_does() {
    assert_eq!(cmd_argv("tests/x.py::t"), CmdForm::NotCmd);
    assert_eq!(
        cmd_argv("  CmD:  a  'b c' "),
        CmdForm::Argv(vec!["a".into(), "b c".into()])
    );
    assert_eq!(cmd_argv("cmd:"), CmdForm::Problem("empty", String::new()));
    assert_eq!(
        cmd_argv("cmd: 'x"),
        CmdForm::Problem("unparseable", "No closing quotation".into())
    );
    // Four characters that merely look like it are not the prefix.
    assert_eq!(cmd_argv("cmd; a"), CmdForm::NotCmd);
    assert_eq!(cmd_argv("c\u{212a}d:"), CmdForm::NotCmd);
}

#[test]
fn a_sql_check_never_writes_and_never_creates_the_database() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("a.db");
    rusqlite::Connection::open(&db)
        .unwrap()
        .execute_batch("CREATE TABLE t (x INT); INSERT INTO t VALUES (1);")
        .unwrap();
    for sql in [
        "INSERT INTO t VALUES (2)",
        "DELETE FROM t",
        "DROP TABLE t",
        "CREATE TABLE u (x)",
        "UPDATE t SET x = 9",
        "PRAGMA user_version = 7",
    ] {
        let c = run_sql_check(sql, &db);
        assert_eq!(c["passed"], false, "{sql}");
    }
    let rows: i64 = rusqlite::Connection::open(&db)
        .unwrap()
        .query_row("SELECT COUNT(*) FROM t WHERE x = 1", [], |r| r.get(0))
        .unwrap();
    assert_eq!(rows, 1, "the table is as it was");
    let version: i64 = rusqlite::Connection::open(&db)
        .unwrap()
        .query_row("PRAGMA user_version", [], |r| r.get(0))
        .unwrap();
    assert_eq!(version, 0);

    let missing = dir.path().join("missing.db");
    let c = run_sql_check("SELECT 1", &missing);
    assert_eq!(
        c["error"],
        Value::String("unable to open database file".into())
    );
    assert!(!Path::new(&missing).exists());
}
