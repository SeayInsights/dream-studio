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
    // The checks run here inherit this process's environment, and the executor reads
    // `DS_PYTHON`, `DS_ADAPTER_ID` and `CLAUDE_SESSION_ID` itself.
    ds_golden::hermetic::scrub_process();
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

const ATTACH_REFUSAL: &str = "SQL-CHECK refused: ATTACH and DETACH are not allowed -- a check \
    reads only the authority database (VACUUM INTO attaches its target, so it is refused with \
    them)";
const PRAGMA_REFUSAL: &str = "SQL-CHECK refused: PRAGMA statements are not allowed -- a check \
    may not read or change connection state (the table-valued pragma_*() functions, such as \
    pragma_table_info, are allowed)";

const STATEMENT_REFUSAL: &str = "SQL-CHECK refused: a check is one read-only SELECT statement -- \
    CREATE, INSERT, UPDATE, DELETE, DROP, ALTER, ANALYZE, REINDEX, BEGIN, COMMIT, ROLLBACK, \
    SAVEPOINT and RELEASE are not allowed, so a check leaves nothing behind for the next check \
    on the same connection";

/// The same statements, and the same texts, as `test_attach_and_pragma_are_refused` in
/// `tests/unit/test_close_gates.py`; `executor_parity.rs` runs Python on them too.
#[test]
fn attach_and_pragma_are_refused_like_python() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("main.db");
    let other = dir.path().join("other.db");
    for (path, value) in [(&db, "m"), (&other, "SECRET")] {
        rusqlite::Connection::open(path)
            .unwrap()
            .execute_batch(&format!(
                "CREATE TABLE t (x); INSERT INTO t VALUES ('{value}');"
            ))
            .unwrap();
    }
    let other_path = other.to_str().unwrap().replace('\\', "/");
    let copy = dir.path().join("copy.db");
    let copy_path = copy.to_str().unwrap().replace('\\', "/");

    let attach = [
        format!("ATTACH DATABASE '{other_path}' AS o"),
        format!("attach '{other_path}' as o"),
        format!("  \n\t/* x */ -- y\n ATTACH '{other_path}' AS o"),
        "ATTACH ':memory:' AS m2".to_string(),
        "DETACH DATABASE o".to_string(),
        format!("VACUUM INTO '{copy_path}'"),
        // The refused first statement wins over "one statement at a time".
        format!("ATTACH '{other_path}' AS o; SELECT 1"),
    ];
    let pragma = [
        "PRAGMA user_version",
        "pragma user_version",
        "  /* c */ -- d\n PrAgMa user_version",
        "PRAGMA query_only = 0",
        "PRAGMA main.cache_size",
        "PRAGMA table_info(t)",
        "PRAGMA no_such_pragma",
        "EXPLAIN PRAGMA user_version",
        "PRAGMA user_version; SELECT 1",
    ];
    for sql in &attach {
        let c = run_sql_check(sql, &db);
        assert_eq!(c["passed"], false, "{sql}");
        assert_eq!(c["error"], ATTACH_REFUSAL, "{sql}");
    }
    for sql in pragma {
        let c = run_sql_check(sql, &db);
        assert_eq!(c["passed"], false, "{sql}");
        assert_eq!(c["error"], PRAGMA_REFUSAL, "{sql}");
    }
    assert!(!copy.exists(), "VACUUM INTO must not have written a file");

    // A truthy PRAGMA used to pass a check that asserted nothing.
    rusqlite::Connection::open(&db)
        .unwrap()
        .execute_batch("PRAGMA user_version = 7")
        .unwrap();
    assert_eq!(run_sql_check("PRAGMA user_version", &db)["passed"], false);

    // What stays allowed, including the table-valued pragma functions, and sqlite's own rule
    // about a second statement.
    for sql in [
        "SELECT 1 WHERE 1 = 1",
        "SELECT COUNT(*) FROM pragma_table_info('t') WHERE name = 'x'",
        "SELECT 1 FROM pragma_table_info('t')",
        "SELECT COUNT(*) FROM pragma_database_list",
        "WITH c AS (SELECT 1 AS v) SELECT v FROM c",
        "SELECT 'PRAGMA ATTACH'",
    ] {
        let c = run_sql_check(sql, &db);
        assert_eq!(c["passed"], true, "{sql}");
        assert_eq!(c["error"], Value::Null, "{sql}");
    }
    assert_eq!(
        run_sql_check("SELECT 1; PRAGMA user_version", &db)["error"],
        "You can only execute one statement at a time."
    );
}

/// The same statements and text as `test_a_check_cannot_create_temp_state` in
/// `tests/unit/test_close_gates.py`, and the same read-only forms as
/// `test_a_sql_check_that_is_a_select_is_still_accepted`. A check that leaves a temp table, a
/// view, a trigger or an open transaction behind changes what the next check on the connection
/// sees; `mode=ro` does not stop any of them.
#[test]
fn temp_state_is_refused_like_python() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("main.db");
    rusqlite::Connection::open(&db)
        .unwrap()
        .execute_batch("CREATE TABLE t (x); CREATE INDEX ti ON t (x); INSERT INTO t VALUES ('m');")
        .unwrap();

    for sql in [
        "CREATE TEMP TABLE leak AS SELECT 42 AS v",
        "CREATE TEMPORARY TABLE leak (v)",
        "create temp table leak (v)",
        "  /* x */ -- y\n CREATE TEMP TABLE leak (v)",
        "CREATE TEMP VIEW leak AS SELECT 42 AS v",
        "CREATE TEMP TRIGGER leak AFTER INSERT ON t BEGIN SELECT 1; END",
        "CREATE TABLE leak (v)",
        "BEGIN",
        "begin immediate",
        "BEGIN TRANSACTION",
        "COMMIT",
        "END",
        "ROLLBACK",
        "SAVEPOINT sp",
        "RELEASE sp",
        "ROLLBACK TO sp",
        "INSERT INTO t VALUES ('x')",
        "REPLACE INTO t VALUES ('x')",
        "UPDATE t SET x = 'y'",
        "DELETE FROM t",
        "DROP TABLE t",
        "ANALYZE",
        "ANALYZE t",
        // REINDEX is an action only when there is an index to rebuild
        "REINDEX",
        "ALTER TABLE t ADD COLUMN y",
        "ALTER TABLE t RENAME TO u",
        "WITH c AS (SELECT 1) DELETE FROM t WHERE x IN (SELECT * FROM c)",
        "WITH c AS (SELECT 1) INSERT INTO t SELECT * FROM c",
        "EXPLAIN CREATE TEMP TABLE leak (v)",
        // The refused first statement wins over "one statement at a time".
        "BEGIN; SELECT 1",
    ] {
        let c = run_sql_check(sql, &db);
        assert_eq!(c["passed"], false, "{sql}");
        assert_eq!(c["error"], STATEMENT_REFUSAL, "{sql}");
    }

    // What stays allowed: every SELECT-shaped form a real check is made of.
    for sql in [
        "SELECT 1",
        "SELECT 1 WHERE EXISTS (SELECT 1 FROM t WHERE x = 'm')",
        "SELECT COUNT(*) FROM t",
        "SELECT 1 FROM t a JOIN t b ON a.x = b.x WHERE a.x = 'm'",
        "SELECT 1 WHERE (SELECT COUNT(*) FROM t) = 1 AND 'm' IN (SELECT x FROM t)",
        "WITH c AS (SELECT 1 AS v) SELECT v FROM c",
        "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 3) \
         SELECT COUNT(*) FROM c",
        "VALUES (1)",
        "SELECT 1 UNION SELECT 2",
        "SELECT json_extract('{\"a\": 1}', '$.a')",
        "SELECT COUNT(*) FROM json_each('[1, 2]')",
        "SELECT COUNT(*) FROM pragma_table_info('t')",
        "SELECT COUNT(*) FROM sqlite_master WHERE name = 't'",
        "SELECT 1 WHERE date('now') IS NOT NULL",
    ] {
        let c = run_sql_check(sql, &db);
        assert_eq!(c["error"], Value::Null, "{sql}");
        assert_eq!(c["passed"], true, "{sql}");
    }
    assert_eq!(
        run_sql_check("EXPLAIN SELECT 1", &db)["error"],
        Value::Null,
        "EXPLAIN of a read is a read"
    );

    // Nothing the refused statements asked for happened.
    let conn = rusqlite::Connection::open(&db).unwrap();
    let rows: Vec<String> = conn
        .prepare("SELECT x FROM t")
        .unwrap()
        .query_map([], |r| r.get(0))
        .unwrap()
        .map(Result::unwrap)
        .collect();
    assert_eq!(rows, ["m"]);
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

/// The same statements and texts as `test_a_read_of_a_virtual_table_that_writes_internally_is_accepted`
/// in `tests/unit/test_close_gates.py`. SQLite's rtree module INSERTs and DELETEs its shadow
/// tables while a plain SELECT runs; that read is accepted, and a write that IS the statement is
/// refused. (`an_rtree_read_is_accepted_only_for_a_declared_virtual_tables_shadow_tables`, in
/// `src/executor.rs`, is the half that tells judging every action from judging the first.)
#[test]
fn a_read_of_a_virtual_table_that_writes_internally_is_accepted() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("rtree.db");
    rusqlite::Connection::open(&db)
        .unwrap()
        .execute_batch(
            "CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1); \
             INSERT INTO rt VALUES (1, 0, 1), (2, 5, 6); \
             CREATE VIEW rt_view AS SELECT id FROM rt; \
             CREATE TABLE t (x); INSERT INTO t VALUES ('m');",
        )
        .unwrap();

    for sql in [
        "SELECT count(*) FROM rt",
        "SELECT 1 WHERE (SELECT count(*) FROM rt) = 2",
        "WITH c AS (SELECT count(*) AS n FROM rt) SELECT n FROM c",
        "SELECT count(*) FROM rt_view",
        "SELECT id FROM rt WHERE x0 >= 0 ORDER BY id",
        "SELECT 1 FROM pragma_integrity_check WHERE integrity_check = 'ok'",
        "SELECT * FROM pragma_integrity_check",
        "SELECT count(*) FROM rt JOIN t ON t.x = 'm'",
    ] {
        let c = run_sql_check(sql, &db);
        assert_eq!(c["error"], Value::Null, "{sql}");
        assert_eq!(c["passed"], true, "{sql}");
    }
    assert_eq!(run_sql_check("SELECT count(*) FROM rt", &db)["result"], 2);
    assert_eq!(
        run_sql_check("SELECT * FROM pragma_integrity_check", &db)["result"],
        "ok"
    );

    for sql in [
        "INSERT INTO rt VALUES (3, 7, 8)",
        "DELETE FROM rt",
        "UPDATE rt SET x1 = 9",
        "INSERT INTO rt_node VALUES (9, x'00')",
        "DELETE FROM rt_node WHERE nodeno = 1",
        "UPDATE rt_node SET data = x'00' WHERE nodeno = 1",
        "INSERT INTO rt_parent VALUES (7, 7)",
        "WITH c AS (SELECT 1) DELETE FROM rt WHERE id IN (SELECT * FROM c)",
    ] {
        let c = run_sql_check(sql, &db);
        assert_eq!(c["passed"], false, "{sql}");
        assert_eq!(c["error"], STATEMENT_REFUSAL, "{sql}");
    }
    let rows: i64 = rusqlite::Connection::open(&db)
        .unwrap()
        .query_row("SELECT count(*) FROM rt", [], |r| r.get(0))
        .unwrap();
    assert_eq!(rows, 2, "the refused writes did not happen");
}

const PRAGMA_OR_STATEMENT: [&str; 2] = [STATEMENT_REFUSAL, PRAGMA_REFUSAL];

/// DEF-21, and `test_a_virtual_table_that_shares_a_prefix_is_not_a_shadow_table` in
/// `tests/unit/test_close_gates.py`. A virtual table whose name is another's plus `_<suffix>`
/// (`rt` and `rt_aux`, `ft` and `ft_x`) is not that table's shadow table, so a write to it is a
/// write: refused. A plain read of every one of them is accepted, whatever the case of the name.
#[test]
fn a_write_to_a_prefix_sharing_virtual_table_is_refused() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("prefix.db");
    rusqlite::Connection::open(&db)
        .unwrap()
        .execute_batch(
            "CREATE VIRTUAL TABLE rt USING rtree(id, x0, x1); \
             CREATE VIRTUAL TABLE rt_aux USING rtree(id, a, b); \
             CREATE VIRTUAL TABLE Mixed USING rtree(id, x0, x1); \
             CREATE VIRTUAL TABLE ft USING fts5(c); \
             CREATE VIRTUAL TABLE ft_x USING fts5(c); \
             CREATE VIRTUAL TABLE f4 USING fts4(c); \
             CREATE VIRTUAL TABLE f4_x USING fts4(c); \
             CREATE VIRTUAL TABLE f3 USING fts3(c); \
             CREATE VIRTUAL TABLE f3_x USING fts3(c); \
             INSERT INTO rt VALUES (1, 0, 1); INSERT INTO rt_aux VALUES (1, 0, 1); \
             INSERT INTO Mixed VALUES (1, 0, 1); \
             INSERT INTO ft VALUES ('a'); INSERT INTO ft_x VALUES ('a'); \
             INSERT INTO f4 VALUES ('a'); INSERT INTO f4_x VALUES ('a'); \
             INSERT INTO f3 VALUES ('a'); INSERT INTO f3_x VALUES ('a');",
        )
        .unwrap();

    for table in [
        "rt", "rt_aux", "Mixed", "mixed", "ft", "ft_x", "f4", "f4_x", "f3", "f3_x",
    ] {
        let c = run_sql_check(&format!("SELECT count(*) FROM {table}"), &db);
        assert_eq!(c["error"], Value::Null, "{table}");
        assert_eq!(c["result"], 1, "{table}");
    }

    // rtree: the refusal class is the same on every SQLite, because the rtree module prepares
    // SELECTs of its own, never a PRAGMA.
    for sql in [
        "DELETE FROM rt_aux",
        "UPDATE rt_aux SET b = 9",
        "INSERT INTO rt_aux VALUES (2, 0, 1)",
        "DELETE FROM rt_aux_node WHERE nodeno = 1",
    ] {
        let c = run_sql_check(sql, &db);
        assert_eq!(c["passed"], false, "{sql}");
        assert_eq!(c["error"], STATEMENT_REFUSAL, "{sql}");
    }
    // FTS: a SQLite version difference. Connecting an FTS table prepares `PRAGMA data_version`,
    // and whether that comes before the DELETE or UPDATE that named the table depends on the
    // SQLite version, so the statement is refused as "a PRAGMA statement" on some and as "not a
    // read-only SELECT" on others. The verdict is the same everywhere; only the class differs,
    // which is why these are not in the live Python comparison of `executor_parity.rs`.
    for sql in [
        "DELETE FROM ft_x",
        "UPDATE ft_x SET c = 'z'",
        "DELETE FROM f4_x",
        "UPDATE f4_x SET c = 'z'",
        "DELETE FROM f3_x",
        "UPDATE f3_x SET c = 'z'",
    ] {
        let c = run_sql_check(sql, &db);
        assert_eq!(c["passed"], false, "{sql}");
        assert!(
            PRAGMA_OR_STATEMENT.contains(&c["error"].as_str().unwrap()),
            "{sql}"
        );
    }
    // A write to a REAL FTS shadow table is a plain table write: the statement refusal, always.
    for sql in [
        "DELETE FROM ft_data",
        "UPDATE ft_content SET c0 = 'q'",
        "DELETE FROM ft_x_idx",
        "DELETE FROM f4_segdir",
        "UPDATE f4_content SET c0c = 'q'",
        "UPDATE f3_x_segments SET block = x'00'",
    ] {
        let c = run_sql_check(sql, &db);
        assert_eq!(c["passed"], false, "{sql}");
        assert_eq!(c["error"], STATEMENT_REFUSAL, "{sql}");
    }
}
