//! Parity between `verify_executor.run_executable_checks` and `ds_checks::run_executable_checks`.
//!
//! Each scenario is a list of tasks whose acceptance criteria hold check lines. Python runs
//! them (with the telemetry emission turned off, so nothing is written to the spool) and so
//! does the port, on the same authority database and in the same project root, and the two
//! `{title: [check, ...]}` documents are compared whole, key order included. Two fields are
//! the process's own and are normalised: the runner's `host` and `pid`; and a pytest summary's
//! elapsed time. Skipped, with a message, without a Python that can import `core`.

mod common;

use std::path::Path;

use common::{
    cmd_python, crash_notes, describe_exit, describe_exit_on, has_pytest, head_db, py,
    usable_python,
};
use ds_authority::close_gates::Task;
use ds_checks::{results_json, run_executable_checks, Options};
use regex::Regex;
use rusqlite::types::Value as Sql;
use serde_json::{json, Value};

const PY_RUN: &str = r#"
import json, sys
from pathlib import Path
import core.work_orders.verify_executor as ve
ve._emit_validation_result_event = lambda check: None
spec = json.load(open(sys.argv[1], encoding="utf-8"))
ve._TEST_CHECK_TIMEOUT = spec["timeout"]
root = Path(spec["project_root"]) if spec.get("project_root") else None
res = ve.run_executable_checks(spec["tasks"], Path(spec["db"]), root)
sys.stdout.reconfigure(encoding="utf-8")
print(json.dumps(res, default=repr, ensure_ascii=False))
"#;

fn task(title: &str, ac: &str) -> Task {
    Task {
        task_id: Sql::Text(format!("id-{title}")),
        title: Sql::Text(title.into()),
        description: String::new(),
        status: Sql::Text("pending".into()),
        acceptance_criteria: ac.into(),
    }
}

/// The volatile parts of a result: who and when, not what.
fn normalise(mut doc: Value) -> Value {
    let timing = Regex::new(r"in \d+\.\d+s").unwrap();
    if let Value::Object(tasks) = &mut doc {
        for checks in tasks.values_mut() {
            for check in checks.as_array_mut().unwrap() {
                if let Some(runner) = check.get_mut("runner").and_then(Value::as_object_mut) {
                    runner.remove("host");
                    runner.remove("pid");
                }
                if let Some(Value::String(text)) = check.get_mut("result") {
                    *text = timing.replace_all(text, "in Ns").into_owned();
                }
                if let Some(Value::String(text)) = check.get_mut("error") {
                    *text = timing.replace_all(text, "in Ns").into_owned();
                }
            }
        }
    }
    doc
}

struct Scenario<'a> {
    exe: &'a str,
    db: &'a Path,
    root: Option<&'a Path>,
    timeout: u64,
    work: &'a Path,
}

impl Scenario<'_> {
    /// Run `tasks` through both and require the same document.
    fn same(&self, name: &str, tasks: &[Task]) -> Value {
        let spec = json!({
            "tasks": tasks.iter().map(|t| json!({
                "title": match &t.title { Sql::Text(s) => s.clone(), _ => String::new() },
                "acceptance_criteria": t.acceptance_criteria,
            })).collect::<Vec<_>>(),
            "db": self.db.to_str().unwrap(),
            "project_root": self.root.map(|p| p.to_str().unwrap()),
            "timeout": self.timeout,
        });
        let spec_path = self.work.join(format!("{name}.json"));
        std::fs::write(&spec_path, spec.to_string()).unwrap();
        let python = py(self.exe, PY_RUN, &[spec_path.to_str().unwrap()])
            .unwrap_or_else(|e| panic!("{name}: python failed: {e}"));
        let python: Value = serde_json::from_str(python.trim()).unwrap();

        let opts = Options {
            python: self.exe.to_string(),
            timeout: std::time::Duration::from_secs(self.timeout),
        };
        let results = run_executable_checks(tasks, self.db, self.root, &opts);
        let rust = results_json(&results);

        // A child that crashed (0xC0000005 ...) fails this comparison like any other difference;
        // say which executor's child it was and with what raw status, before the diff buries it.
        let mut notes = crash_notes("the Rust executor (ds_native::contain::run)", &rust);
        notes.extend(crash_notes("the Python reference executor", &python));
        for note in &notes {
            eprintln!("{name}: {note}");
        }
        let (python, rust) = (normalise(python), normalise(rust));
        assert_eq!(
            serde_json::to_string_pretty(&rust).unwrap(),
            serde_json::to_string_pretty(&python).unwrap(),
            "{name}: the port and Python disagree. {}",
            notes.join(" ")
        );
        rust
    }
}

fn check<'a>(doc: &'a Value, title: &str, n: usize) -> &'a Value {
    &doc[title][n]
}

#[test]
fn sql_checks_match_python() {
    let Some(exe) = usable_python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let db = head_db(dir.path());
    rusqlite::Connection::open(&db)
        .unwrap()
        .execute_batch(
            "CREATE VIRTUAL TABLE zz_rt USING rtree(id, x0, x1); \
             INSERT INTO zz_rt VALUES (1, 0, 1), (2, 5, 6); \
             CREATE VIRTUAL TABLE zz_rt_aux USING rtree(id, a, b); \
             INSERT INTO zz_rt_aux VALUES (1, 0, 1); \
             CREATE VIRTUAL TABLE ZZ_Mixed USING rtree(id, x0, x1); \
             INSERT INTO ZZ_Mixed VALUES (1, 0, 1); \
             CREATE VIRTUAL TABLE zz_ft USING fts5(c); \
             CREATE VIRTUAL TABLE zz_ft_x USING fts5(c); \
             INSERT INTO zz_ft VALUES ('a'); INSERT INTO zz_ft_x VALUES ('a'); \
             CREATE VIRTUAL TABLE zz_f4 USING fts4(c); \
             CREATE VIRTUAL TABLE zz_f4_x USING fts4(c); \
             INSERT INTO zz_f4 VALUES ('a'); INSERT INTO zz_f4_x VALUES ('a'); \
             CREATE VIRTUAL TABLE zz_f3 USING fts3(c); \
             CREATE VIRTUAL TABLE zz_f3_x USING fts3(c); \
             INSERT INTO zz_f3 VALUES ('a'); INSERT INTO zz_f3_x VALUES ('a');",
        )
        .unwrap();
    let cases: &[&str] = &[
        "SELECT 1 WHERE 1 = 1",
        "SELECT 1 WHERE 1 = 0",
        "SELECT 0",
        "SELECT NULL",
        "SELECT ''",
        "SELECT '0'",
        "SELECT 'x'",
        "SELECT 0.0",
        "SELECT -0.0",
        "SELECT 2.5",
        "SELECT 1.0",
        "SELECT -1",
        "SELECT 9223372036854775807",
        "SELECT 'caf\u{e9} \u{2014} \u{1f600}'",
        "SELECT x'00ff27'",
        "SELECT x''",
        "SELECT x'4142'",
        "SELECT COUNT(*) FROM business_work_orders",
        "SELECT 1 WHERE EXISTS (SELECT 1 FROM sqlite_master WHERE name = 'business_work_orders')",
        "SELECT 1 FROM business_work_orders",
        "SELECT MAX(version) FROM _schema_version",
        "SELEC 1",
        "SELECT * FROM no_such_table",
        "SELECT no_such_column FROM business_work_orders",
        "SELECT 1; SELECT 2",
        "SELECT 1;",
        "SELECT 1; -- done",
        "SELECT ?",
        "INSERT INTO business_work_orders(work_order_id) VALUES ('x')",
        "CREATE TABLE zz (x)",
        "DELETE FROM business_work_orders",
        "PRAGMA user_version",
        "PRAGMA no_such_pragma",
        "-- only a comment",
        "",
        "SELECT 1 +",
        "SELECT 'unterminated",
        "SELECT 1 /* trailing */",
        "SELECT -2.5",
        "SELECT 0.5",
        // What a check may not do (DEF-4): the same refusal text from both runners.
        "ATTACH DATABASE ':memory:' AS o",
        "attach ':memory:' as o",
        "  /* c */ ATTACH ':memory:' AS o",
        "DETACH DATABASE o",
        "ATTACH ':memory:' AS o; SELECT 1",
        "PRAGMA user_version = 7",
        "pragma user_version",
        "  /* c */ PrAgMa user_version",
        "PRAGMA query_only = 0",
        "PRAGMA table_info(business_work_orders)",
        "EXPLAIN PRAGMA user_version",
        "PRAGMA user_version; SELECT 1",
        "SELECT 1 FROM pragma_table_info('business_work_orders')",
        "SELECT COUNT(*) FROM pragma_table_info('business_work_orders') WHERE name = 'title'",
        "SELECT COUNT(*) FROM pragma_database_list",
        "SELECT 'PRAGMA ATTACH'",
        // What leaves state behind for the next check (DEF-14): the same refusal text.
        "CREATE TEMP TABLE leak AS SELECT 42 AS v",
        "  /* c */ create temporary table leak (v)",
        "CREATE TEMP VIEW leak AS SELECT 42 AS v",
        "BEGIN",
        "begin immediate",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT sp",
        "RELEASE sp",
        "INSERT INTO business_work_orders(work_order_id) VALUES ('x')",
        "WITH c AS (SELECT 1) DELETE FROM business_work_orders WHERE work_order_id IN c",
        "ANALYZE",
        "REINDEX",
        "ALTER TABLE business_work_orders ADD COLUMN zz_added",
        "DELETE FROM zz_rt_node WHERE nodeno = 1",
        "INSERT INTO zz_rt_parent VALUES (7, 7)",
        // A virtual table whose name only starts with another's is not that one's shadow table
        // (DEF-21): writing it is refused, however the engines order the actions. DELETE and UPDATE
        // of a prefix-sharing FTS table are not here: connecting an FTS table prepares `PRAGMA
        // data_version` and SQLite versions differ in whether that comes before the DELETE, so the
        // refusal TEXT (never the verdict) can differ between Python's SQLite and the bundled one
        // (see `a_write_to_a_prefix_sharing_fts_table_is_refused` in executor_unit.rs).
        "DELETE FROM zz_rt_aux",
        "UPDATE zz_rt_aux SET b = 9",
        // and a write to a REAL shadow table is refused with the same text
        "DELETE FROM zz_rt_aux_node WHERE nodeno = 1",
        "DELETE FROM zz_ft_data",
        "UPDATE zz_ft_content SET c0 = 'q'",
        "DELETE FROM zz_ft_x_idx",
        "DELETE FROM zz_f4_segdir",
        "UPDATE zz_f4_content SET c0c = 'q'",
        "UPDATE zz_f3_segments SET block = x'00'",
        "DELETE FROM zz_f3_x_content",
        "BEGIN; SELECT 1",
        "SELECT 1 WHERE EXISTS (SELECT 1 FROM sqlite_master WHERE name = 'business_work_orders')",
        "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 3) \
         SELECT COUNT(*) FROM c",
        "SELECT COUNT(*) FROM json_each('[1, 2]')",
        // A read of a virtual table that writes its shadow tables while it runs: accepted, and
        // the answer is the same from both runners.
        "SELECT COUNT(*) FROM zz_rt",
        "SELECT 1 WHERE (SELECT COUNT(*) FROM zz_rt) = 2",
        "SELECT * FROM pragma_integrity_check",
        "SELECT COUNT(*) FROM zz_rt_aux",
        "SELECT COUNT(*) FROM ZZ_Mixed",
        "SELECT COUNT(*) FROM zz_mixed",
        "SELECT COUNT(*) FROM zz_ft_x WHERE zz_ft_x MATCH 'a'",
        "SELECT COUNT(*) FROM zz_ft WHERE zz_ft MATCH 'a'",
        "SELECT COUNT(*) FROM zz_f4_x WHERE zz_f4_x MATCH 'a'",
        "SELECT COUNT(*) FROM zz_f3_x",
        "SELECT 1 WHERE (SELECT COUNT(*) FROM zz_rt_aux) = 1 AND (SELECT COUNT(*) FROM zz_ft_x) = 1",
    ];
    let vacuum_target = dir.path().join("vacuumed.db");
    let vacuum = format!(
        "VACUUM INTO '{}'",
        vacuum_target.to_str().unwrap().replace('\\', "/")
    );
    let tasks: Vec<Task> = cases
        .iter()
        .copied()
        .chain(std::iter::once(vacuum.as_str()))
        .enumerate()
        .map(|(i, sql)| task(&format!("sql{i}"), &format!("SQL-CHECK: {sql}")))
        .collect();
    let s = Scenario {
        exe: &exe,
        db: &db,
        root: None,
        timeout: 60,
        work: dir.path(),
    };
    let doc = s.same("sql", &tasks);
    // Not vacuous: both outcomes occur.
    let passed = |i: usize| doc[format!("sql{i}")][0]["passed"].as_bool().unwrap();
    assert!(passed(0) && !passed(1) && !passed(2) && passed(5));
    assert_eq!(
        check(&doc, "sql1", 0)["error"],
        "SQL-CHECK returned no rows \u{2014} condition false"
    );
    assert!(doc["sql21"][0]["error"]
        .as_str()
        .unwrap()
        .contains("syntax error"));
    // A write is no longer left to the read-only connection: it is refused as not a SELECT.
    assert!(doc["sql28"][0]["error"]
        .as_str()
        .unwrap()
        .starts_with("SQL-CHECK refused: a check is one read-only SELECT statement"));
    // The refusals are real refusals, not two runners agreeing on "no rows".
    let refused = |i: usize, what: &str| {
        let error = doc[format!("sql{i}")][0]["error"].as_str().unwrap();
        assert!(error.starts_with(what), "sql{i}: {error}");
    };
    let n = cases.len();
    let at = |sql: &str| cases.iter().position(|c| *c == sql).unwrap();
    let first_attach = at("ATTACH DATABASE ':memory:' AS o");
    let first_pragma = at("PRAGMA user_version = 7");
    let multi = at("PRAGMA user_version; SELECT 1");
    // The last of the ATTACH cases is "ATTACH ...; SELECT 1": the refused first statement wins.
    for i in first_attach..first_pragma {
        refused(i, "SQL-CHECK refused: ATTACH and DETACH");
    }
    for i in first_pragma..multi + 1 {
        refused(i, "SQL-CHECK refused: PRAGMA statements");
    }
    for i in multi + 1..multi + 5 {
        assert!(passed(i), "sql{i}");
    }
    refused(n, "SQL-CHECK refused: ATTACH and DETACH");
    let first_state = at("CREATE TEMP TABLE leak AS SELECT 42 AS v");
    let last_state = at("BEGIN; SELECT 1");
    for i in first_state..last_state + 1 {
        refused(
            i,
            "SQL-CHECK refused: a check is one read-only SELECT statement",
        );
    }
    for i in last_state + 1..n {
        assert!(passed(i), "sql{i}");
    }
    assert!(!vacuum_target.exists(), "VACUUM INTO wrote a file");

    // A database that is not there.
    let missing = dir.path().join("nope.db");
    let s = Scenario { db: &missing, ..s };
    s.same("sqlmissing", &[task("m", "SQL-CHECK: SELECT 1")]);
    assert!(
        !missing.exists(),
        "a read-only check never creates the file"
    );
}

#[test]
fn unknown_kinds_and_line_shapes_match_python() {
    let Some(exe) = usable_python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let db = head_db(dir.path());
    let tasks = vec![
        task("prose", "The thing works.\nNo checks here.\n"),
        task("unknown", "PERF-CHECK: p95 < 20ms\nFOO_1-CHECK: x"),
        task("lower", "sql-check: select 1\n   test-check: cmd:\n"),
        task("spaced", "TEST-CHECK : cmd: nothing\nSQL-CHECK:SELECT 1"),
        task("dup", "SQL-CHECK: SELECT 1"),
        task("other", "SQL-CHECK: SELECT 0"),
        task("dup", "SQL-CHECK: SELECT 0\nSQL-CHECK: SELECT 1"),
        task("none", ""),
        task("crlf", "SQL-CHECK: SELECT 1\r\nSQL-CHECK: SELECT 0\r\n"),
    ];
    let s = Scenario {
        exe: &exe,
        db: &db,
        root: None,
        timeout: 60,
        work: dir.path(),
    };
    let doc = s.same("shapes", &tasks);
    assert!(doc.get("prose").is_none() && doc.get("none").is_none());
    assert_eq!(
        doc["dup"].as_array().unwrap().len(),
        2,
        "a later title replaces the earlier"
    );
}

#[test]
fn cmd_test_checks_match_python() {
    let Some(exe) = usable_python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let db = head_db(dir.path());
    let root = tempfile::tempdir().unwrap();
    let p = cmd_python(&exe);
    let cases: Vec<String> = vec![
        format!("cmd: {p} -c \"print('hi')\""),
        format!("CMD: {p} -c \"print('hi')\""),
        format!("  cmd:   {p}   -c   \"print(1)\"  "),
        format!("cmd: {p} -c \"import sys; sys.exit(3)\""),
        format!("cmd: {p} -c \"import sys; print('out'); sys.stderr.write('err'); sys.exit(1)\""),
        format!("cmd: {p} -c \"import sys; sys.stdout.buffer.write(b'a\\r\\nb\\rc\\n')\""),
        format!("cmd: {p} -c \"print('x' * 5000)\""),
        format!("cmd: {p} -c \"import sys; sys.stdout.reconfigure(encoding='utf-8'); print('caf\u{e9} \u{2014} \u{1f600}')\""),
        format!("cmd: {p} -c \"import sys; sys.stdout.buffer.write(b'ok \\xff\\xfe end')\""),
        format!("cmd: {p} -c \"import sys; sys.stdout.write('o' * 1500); sys.stderr.write('e' * 1500)\""),
        format!("cmd: {p} -c \"import os; print(os.getcwd())\""),
        "cmd:".to_string(),
        "cmd:    ".to_string(),
        "cmd: 'unterminated".to_string(),
        "cmd: abc\\".to_string(),
        format!("cmd: {p} -c \"print('a b')\" 'c d'"),
        format!("cmd: {p} -c \"import sys; sys.exit(4)\""),
        format!("cmd: {p} -c \"import sys; sys.exit(5)\""),
    ];
    let tasks: Vec<Task> = cases
        .iter()
        .enumerate()
        .map(|(i, c)| task(&format!("c{i}"), &format!("TEST-CHECK: {c}")))
        .collect();
    let s = Scenario {
        exe: &exe,
        db: &db,
        root: Some(root.path()),
        timeout: 120,
        work: dir.path(),
    };
    let doc = s.same("cmd", &tasks);
    let c = |i: usize| &doc[format!("c{i}")][0];
    assert_eq!(c(0)["passed"], true);
    assert_eq!(c(3)["exit_code"], 3);
    assert_eq!(c(3)["error"], "TEST-CHECK command exited with code 3");
    assert_eq!(c(5)["result"], "a\nb\nc\n");
    assert_eq!(c(6)["result"].as_str().unwrap().chars().count(), 2000);
    assert!(c(11)["error"].as_str().unwrap().contains("empty command"));
    assert!(c(13)["error"]
        .as_str()
        .unwrap()
        .contains("No closing quotation"));
    assert!(c(14)["error"]
        .as_str()
        .unwrap()
        .contains("No escaped character"));

    // The same checks with no project root: only `ran_in` and the working directory change.
    let s = Scenario { root: None, ..s };
    let doc = s.same("cmd-noroot", &tasks[..4]);
    assert!(doc["c0"][0]["ran_in"]
        .as_str()
        .unwrap()
        .starts_with("the current process directory"));
}

#[test]
fn a_test_check_that_runs_too_long_is_killed_and_reported_as_python_does() {
    let Some(exe) = usable_python() else { return };
    let dir = tempfile::tempdir().unwrap();
    let db = head_db(dir.path());
    let root = tempfile::tempdir().unwrap();
    let p = cmd_python(&exe);
    let tasks = vec![
        task(
            "slow",
            &format!("TEST-CHECK: cmd: {p} -c \"import time; time.sleep(60)\""),
        ),
        task("fast", &format!("TEST-CHECK: cmd: {p} -c \"print(1)\"")),
    ];
    let s = Scenario {
        exe: &exe,
        db: &db,
        root: Some(root.path()),
        timeout: 2,
        work: dir.path(),
    };
    let started = std::time::Instant::now();
    let doc = s.same("timeout", &tasks);
    assert!(
        started.elapsed().as_secs() < 50,
        "the sleep was not waited out"
    );
    assert_eq!(doc["slow"][0]["error"], "TEST-CHECK timed out after 2s");
    assert_eq!(doc["slow"][0]["executed"], false);
    assert_eq!(doc["fast"][0]["passed"], true);
}

#[test]
fn pytest_node_ids_match_python() {
    let Some(exe) = usable_python() else { return };
    if !has_pytest(&exe) {
        eprintln!("note: {exe} has no pytest; the node-id scenarios did not run");
        return;
    }
    let dir = tempfile::tempdir().unwrap();
    let db = head_db(dir.path());
    let root = tempfile::tempdir().unwrap();
    std::fs::create_dir_all(root.path().join("tests")).unwrap();
    std::fs::write(
        root.path().join("tests/test_a.py"),
        "def test_ok():\n    assert True\n\n\ndef test_fail():\n    assert 1 == 2\n",
    )
    .unwrap();
    std::fs::write(
        root.path().join("tests/test_empty.py"),
        "def helper():\n    pass\n",
    )
    .unwrap();
    let cases = [
        "tests/test_a.py::test_ok",
        "tests/test_a.py::test_fail",
        "tests/nope.py",
        "tests/test_a.py::test_missing",
        "tests/test_empty.py",
        "tests/test_a.py",
    ];
    let tasks: Vec<Task> = cases
        .iter()
        .enumerate()
        .map(|(i, c)| task(&format!("p{i}"), &format!("TEST-CHECK: {c}")))
        .collect();
    let s = Scenario {
        exe: &exe,
        db: &db,
        root: Some(root.path()),
        timeout: 120,
        work: dir.path(),
    };
    let doc = s.same("pytest", &tasks);
    let c = |i: usize| &doc[format!("p{i}")][0];
    assert_eq!(c(0)["passed"], true);
    assert_eq!(c(1)["exit_code"], 1);
    assert!(c(1)["error"]
        .as_str()
        .unwrap()
        .starts_with("TEST-CHECK failed: tests ran and FAILED"));
    assert_eq!(c(1)["unaddressed"], false);
    assert_eq!(c(2)["exit_code"], 4);
    assert_eq!(c(2)["unaddressed"], true);
    assert!(c(2)["error"]
        .as_str()
        .unwrap()
        .starts_with("TEST-CHECK could not run:"));
    assert_eq!(c(4)["exit_code"], 5);
    assert_eq!(c(4)["unaddressed"], true);
}

#[test]
fn a_crashed_child_is_named_with_its_raw_status_and_the_executor_that_ran_it() {
    // The access violation seen once, as Python reports it, as Rust's i32 sees it, and in hex.
    for code in [3_221_225_477_i64, -1_073_741_819] {
        let what = describe_exit_on(true, code).expect("a crash");
        assert!(
            what.contains("0xC0000005") && what.contains("ACCESS_VIOLATION"),
            "{what}"
        );
    }
    let doc = json!({
        "ok": [{"exit_code": 0}],
        "p1": [{"exit_code": 1}, {"exit_code": if cfg!(windows) { 3_221_225_477_i64 } else { -11 }}],
        "p2": [{"result": "no exit code recorded"}],
    });
    let notes = crash_notes("the Rust executor", &doc);
    assert_eq!(notes.len(), 1, "{notes:?}");
    assert!(
        notes[0].starts_with("the Rust executor: the command of task p1"),
        "{notes:?}"
    );
    assert!(notes[0].contains("child process"), "{notes:?}");
    assert!(crash_notes("x", &json!({"ok": [{"exit_code": 1}]})).is_empty());
}

#[test]
fn exit_codes_are_named_as_crashes_only_where_they_are_one() {
    // Windows: NTSTATUS severity range 0xC0000000..=0xFFFFFFFE and the breakpoint, seen as an
    // unsigned number (Python, the executor) or as an i32 (ExitStatus::code).
    for (code, named) in [
        (0xBFFF_FFFF_i64, false),
        (0xC000_0000, true),
        (0xC000_0001, true),
        (0xFFFF_FFFE, true),
        (0xFFFF_FFFF, false), // exit(-1): a verdict
        (0x1_0000_0000, false),
        (0x1_C000_0005, false),  // 0xC0000005 plus 2^32: no process returns it
        (-5_368_709_115, false), // 0xC0000005 minus 2 * 2^32
        (0x8000_0003, true),
        (0x8000_0002, false),
        (0x8000_0004, false),
        (-1_073_741_819, true), // 0xC0000005 as an i32
        (-1, false),            // 0xFFFFFFFF
        (-2, true),             // 0xFFFFFFFE
        (-64, true),            // 0xFFFFFFC0: in the range, not a signal
        (i64::from(i32::MIN), false),
        (i64::from(i32::MIN) - 1, false),
        (0, false),
        (1, false),
        (5, false),
        (255, false),
    ] {
        assert_eq!(
            describe_exit_on(true, code).is_some(),
            named,
            "windows {code:#x}"
        );
    }
    assert!(describe_exit_on(true, 0x8000_0003)
        .unwrap()
        .contains("STATUS_BREAKPOINT"));
    // Unix: the executor records a signal as -N; nothing else is a crash.
    for (code, named) in [
        (-65_i64, false),
        (-64, true),
        (-9, true),
        (-1, true),
        (0, false),
        (1, false),
        (255, false),
        (3_221_225_477, false),
        (-1_073_741_819, false),
    ] {
        assert_eq!(
            describe_exit_on(false, code).is_some(),
            named,
            "unix {code}"
        );
    }
    assert_eq!(describe_exit_on(false, -9).unwrap(), "killed by signal 9");
    assert_eq!(
        describe_exit(0),
        None,
        "a plain pass is no crash on either platform"
    );
}

#[test]
fn a_child_that_ends_with_an_ntstatus_code_is_recorded_the_same_in_both_executors() {
    // `os._exit(-1073741819)` is what a crashed process leaves, without crashing anything. Python
    // reports a Windows exit code as an unsigned number; `ExitStatus::code` hands Rust the same
    // 32 bits as a negative i32, so a crash was recorded as -1073741819 on one side only.
    let Some(exe) = usable_python() else {
        // usable_python said "skipped:"; in CI (GitHub sets CI=true) a parity test that did not
        // run is a failure, as rust.yml's `grep "^skipped:"` step also insists.
        assert!(
            std::env::var_os("CI").is_none(),
            "CI must run this parity test: no Python >= 3.11 that imports the repository (set DS_PYTHON)"
        );
        return;
    };
    let dir = tempfile::tempdir().unwrap();
    let db = head_db(dir.path());
    let p = cmd_python(&exe);
    let tasks = vec![task(
        "crash",
        &format!("TEST-CHECK: cmd: {p} -c \"import os; os._exit(-1073741819)\""),
    )];
    let s = Scenario {
        exe: &exe,
        db: &db,
        root: Some(dir.path()),
        timeout: 120,
        work: dir.path(),
    };
    let doc = s.same("ntstatus", &tasks);
    let check = &doc["crash"][0];
    assert_eq!(check["passed"], false);
    let code = check["exit_code"].as_i64().unwrap();
    if cfg!(windows) {
        assert_eq!(
            code, 3_221_225_477,
            "the unsigned status, as Python records it"
        );
        assert_eq!(
            crash_notes("rust", &doc).len(),
            1,
            "and the diagnostic names it"
        );
    }
}
