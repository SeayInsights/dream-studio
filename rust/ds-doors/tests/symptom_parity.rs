//! Parity between the originating-symptom checks of `core/work_orders/close_gates.py`
//! (`_check_originating_symptom`, `symptom_has_executable_check`, `symptom_check_detail`) and
//! [`ds_doors::symptom`], on an authority both sides read and on real git repositories.
//!
//! Each scenario asks a series of questions, one door step each, and compares the port's answer
//! with what Python answered when the fixture was recorded (`rust/tools/regen-golden.sh`; see
//! `ds-golden`). TEST-CHECKs are `cmd: git ...` so no test runner is needed.
//!
//! `symptom_check_detail` is the one place the port refuses: when the work order's commits have
//! a diff, Python decides `diff_related` from a condensed diff the port does not rebuild (see
//! `ds-doors/src/symptom.rs`). The reference prints `{"refused": true}` exactly when Python
//! computed a `diff_related` that is not null, so the port must refuse in those cases and answer
//! identically in every other.

mod common;

use common::{
    check_reads, git_step, repo_steps, seed_project, seed_work_order, write_step, DoorRun, Home,
};
use ds_checks::Options;
use ds_doors::symptom::{
    check_originating_symptom, symptom_check_detail, symptom_has_executable_check,
};
use ds_doors::{DoorError, Env};
use serde_json::{json, Value};

const WO: &str = "5a1b2c3d-1111-4222-8333-444455556666";

fn door(env: &Env, h: &Home, step: &Value) -> Result<DoorRun, DoorError> {
    assert_eq!(step["name"], "symptom");
    let symptom = step["symptom"].as_str().unwrap();
    let root = step["root"].as_str().map(|r| h.root.join(r));
    let db = step["db"]
        .as_str()
        .map(|d| h.root.join(d))
        .unwrap_or_else(|| env.db.clone());
    let doc = match step["op"].as_str().unwrap() {
        "check" => {
            let reason =
                check_originating_symptom(symptom, &db, root.as_deref(), &Options::default());
            json!({ "reason": reason })
        }
        "has" => json!({ "has": symptom_has_executable_check(symptom) }),
        "detail" => {
            match symptom_check_detail(
                symptom,
                &db,
                step["wo"].as_str(),
                root.as_deref(),
                step["title"].as_str(),
            ) {
                Ok(details) => json!({ "details": details }),
                Err(_) => json!({ "refused": true }),
            }
        }
        other => panic!("unknown op {other}"),
    };
    Ok((vec![doc], vec![], 0))
}

fn ask(op: &str, symptom: &str, extra: Value) -> Value {
    let mut step = json!({"kind": "door", "name": "symptom", "op": op, "symptom": symptom,
                          "at": "2030-01-01T00:00:00+00:00"});
    for (k, v) in extra.as_object().unwrap() {
        step[k] = v.clone();
    }
    step
}

fn scenario(steps: Vec<Vec<Value>>) -> Value {
    json!({ "steps": steps.into_iter().flatten().collect::<Vec<_>>() })
}

fn seeded() -> Vec<Value> {
    let mut steps = seed_project("p1", Some("{ROOT}/src"));
    steps.push(seed_work_order(WO, "p1", "WO-SYM-1 - a symptom"));
    steps
}

fn reasons(steps: &[Value]) -> Vec<Value> {
    steps
        .iter()
        .map(|s| s["docs"][0]["reason"].clone())
        .collect()
}

/// SQL-CHECK: passing, falsy of every type, failing to run, and what Python reads as prose.
#[test]
fn sql_checks_pass_fail_or_error_like_python() {
    let symptoms = [
        "",
        "The parser drops a trailing newline.",
        "SQL-CHECK: SELECT COUNT(*) FROM business_projects",
        "SQL-CHECK: SELECT COUNT(*) FROM business_projects WHERE project_id = 'nope'",
        "SQL-CHECK: SELECT 1 WHERE 0",
        "SQL-CHECK: SELECT NULL",
        "SQL-CHECK: SELECT ''",
        "SQL-CHECK: SELECT 0.0",
        "SQL-CHECK: SELECT x''",
        "SQL-CHECK: SELECT 'it''s' WHERE 0",
        "SQL-CHECK: SELECT '\u{e9}' WHERE 0",
        "SQL-CHECK: SELEKT 1",
        "SQL-CHECK: SELECT * FROM no_such_table",
        "SQL-CHECK: DELETE FROM business_projects",
        "SQL-CHECK: SELECT 1; SELECT 2",
        "SQL-CHECK:",
        "SQL-CHECK: SELECT ?",
        "SQL-CHECK:SELECT 1",
        "SQL-CHECK:\tSELECT 0",
        "  \tSQL-CHECK: SELECT 0  ",
        // Not check lines at all: malformed tokens, lower case, a prefix before the token.
        "SQLCHECK: SELECT 0",
        "SQL_CHECK: SELECT 0",
        "sql-check: select 0",
        "Sql-CHECK: SELECT 0",
        "note: SQL-CHECK: SELECT 0",
        // Several lines: prose, a passing check, then the first that fails.
        "Context first.\nSQL-CHECK: SELECT COUNT(*) FROM business_projects\nmore prose\nSQL-CHECK: SELECT 0\nSQL-CHECK: SELEKT",
        "SQL-CHECK: SELECT 1\nSQL-CHECK: SELECT 2\nSQL-CHECK: SELECT 3",
        // Line breaks Python's `splitlines` honours.
        "prose\rSQL-CHECK: SELECT 0",
        "prose\u{2028}SQL-CHECK: SELECT 0",
        "prose\u{85}SQL-CHECK: SELECT 0\u{c}",
        "SQL-CHECK: SELECT 1\r\nSQL-CHECK: SELECT 0\r\n",
    ];
    let asks: Vec<Value> = symptoms
        .iter()
        .map(|s| ask("check", s, json!({"root": "src"})))
        .collect();
    let want = check_reads("symptom_check_sql", &scenario(vec![seeded(), asks]), door);
    let got = reasons(&want);
    assert_eq!(got.iter().filter(|r| r.is_null()).count(), 10);
    let text = |i: usize| got[i].as_str().unwrap_or("");
    assert!(text(3).ends_with("returned 0"), "{}", text(3));
    assert!(text(5).ends_with("returned None"), "{}", text(5));
    assert!(text(6).ends_with("returned ''"), "{}", text(6));
    assert!(text(7).ends_with("returned 0.0"), "{}", text(7));
    assert!(text(11).contains("SQL-CHECK error"), "{}", text(11));
    // A write is refused as not a SELECT, not left to the read-only connection (DEF-14).
    assert!(
        text(13).contains("SQL-CHECK refused: a check is one read-only SELECT statement"),
        "{}",
        text(13)
    );
    assert!(text(14).contains("one statement"), "{}", text(14));
}

/// TEST-CHECK is run, not skipped; an unknown kind is refused; the order of lines decides which
/// is reported; and a runner that cannot even parse the command says so.
#[test]
fn test_checks_and_unknown_kinds_like_python() {
    let long = "x".repeat(250);
    let symptoms = vec![
        "TEST-CHECK: cmd: git --version".to_string(),
        "TEST-CHECK: cmd: git no-such-subcommand-xyz".to_string(),
        "TEST-CHECK: cmd:".to_string(),
        "TEST-CHECK: cmd: 'unterminated".to_string(),
        format!("TEST-CHECK: cmd: '{long}"),
        "FOO-CHECK: anything".to_string(),
        "A1_B-CHECK: anything".to_string(),
        "Test-CHECK: cmd: git no-such-subcommand-xyz".to_string(),
        "TEST_CHECK: cmd: git no-such-subcommand-xyz".to_string(),
        "FOO-CHECK:".to_string(),
        // Which line is reported depends on the order they come in.
        "SQL-CHECK: SELECT 0\nFOO-CHECK: x".to_string(),
        "FOO-CHECK: x\nSQL-CHECK: SELECT 0".to_string(),
        "TEST-CHECK: cmd: git --version\nSQL-CHECK: SELECT 0".to_string(),
        "TEST-CHECK: cmd: git no-such-subcommand-xyz\nSQL-CHECK: SELECT 0".to_string(),
        "SQL-CHECK: SELECT 1\nTEST-CHECK: cmd: git no-such-subcommand-xyz\nFOO-CHECK: x"
            .to_string(),
        "  TEST-CHECK:   cmd: git --version  ".to_string(),
    ];
    let mut asks: Vec<Value> = symptoms
        .iter()
        .map(|s| ask("check", s, json!({"root": "src"})))
        .collect();
    // With no root the check runs in the process directory.
    asks.push(ask("check", "TEST-CHECK: cmd: git --version", json!({})));
    asks.push(ask(
        "check",
        "TEST-CHECK: cmd: git no-such-subcommand-xyz",
        json!({}),
    ));
    let want = check_reads(
        "symptom_check_test",
        &scenario(vec![seeded(), repo_steps("src", &["initial"]), asks]),
        door,
    );
    let got = reasons(&want);
    let text = |i: usize| got[i].as_str().unwrap_or("");
    assert!(got[0].is_null() && got[15].is_null() && got[16].is_null());
    assert!(text(1).contains("TEST-CHECK still failing"), "{}", text(1));
    assert!(
        text(5).contains("unrecognised check kind 'FOO-CHECK'"),
        "{}",
        text(5)
    );
    assert!(text(10).contains("SQL-CHECK still failing"), "{}", text(10));
    assert!(text(11).contains("unrecognised"), "{}", text(11));
    assert!(text(12).contains("SQL-CHECK still failing"), "{}", text(12));
    assert!(
        text(13).contains("TEST-CHECK still failing"),
        "{}",
        text(13)
    );
    assert!(text(4).contains("TEST-CHECK still failing"), "{}", text(4));
    assert!(
        got[7].is_null() && got[8].is_null(),
        "malformed tokens are prose"
    );
}

/// No readable authority: a SQL-CHECK reports it, anything else does not need one.
#[test]
fn an_authority_that_cannot_be_opened_like_python() {
    let extra = json!({"root": "src", "db": "no/such/authority.db"});
    let want = check_reads(
        "symptom_check_no_db",
        &scenario(vec![
            seeded(),
            vec![
                ask("check", "SQL-CHECK: SELECT 1", extra.clone()),
                ask("check", "prose only", extra.clone()),
                ask("check", "TEST-CHECK: cmd: git --version", extra.clone()),
                ask("check", "FOO-CHECK: x\nSQL-CHECK: SELECT 1", extra.clone()),
                ask(
                    "check",
                    "SQL-CHECK: SELECT 1",
                    json!({"db": "no/such/authority.db"}),
                ),
                ask("detail", "SQL-CHECK: SELECT 1", extra.clone()),
                ask("detail", "prose only", extra),
            ],
        ]),
        door,
    );
    let got = reasons(&want);
    assert!(got[0].as_str().unwrap().contains("could not open DB"));
    assert!(got[1].is_null() && got[2].is_null());
    assert!(got[3].as_str().unwrap().contains("unrecognised"));
    assert_eq!(want[5]["docs"][0], json!({"details": []}));
}

#[test]
fn which_symptoms_carry_a_check_this_path_can_run() {
    let symptoms = [
        "",
        "prose",
        "SQL-CHECK: SELECT 1",
        "TEST-CHECK: cmd: git --version",
        "FOO-CHECK: x",
        "FOO-CHECK: x\nSQL-CHECK: SELECT 1",
        "SQL-CHECK:",
        "  SQL-CHECK: x",
        "SQLCHECK: x",
        "sql-check: x",
        "note SQL-CHECK: x",
        "line one\u{2028}TEST-CHECK: y",
        "A-CHECK: z",
        "SQL-CHECK x",
    ];
    let asks: Vec<Value> = symptoms.iter().map(|s| ask("has", s, json!({}))).collect();
    let want = check_reads("symptom_has", &scenario(vec![seeded(), asks]), door);
    let got: Vec<bool> = want
        .iter()
        .map(|s| s["docs"][0]["has"].as_bool().unwrap())
        .collect();
    assert_eq!(
        got,
        [
            false, false, true, true, false, true, true, true, false, false, false, true, false,
            false
        ]
    );
}

/// `symptom_check_detail` where the work order has no commits (or none can be asked for): every
/// field is Python's, `diff_related` is null.
#[test]
fn check_detail_without_git_evidence_matches_python() {
    let asks_with = |root: Option<&str>, symptom: &str| {
        let mut extra = json!({"wo": WO, "title": "WO-SYM-1 - a symptom"});
        if let Some(r) = root {
            extra["root"] = json!(r);
        }
        ask("detail", symptom, extra)
    };
    let symptoms = [
        "",
        "only prose here",
        "SQL-CHECK: SELECT 1",
        "SQL-CHECK: SELECT COUNT(*) FROM business_projects",
        "SQL-CHECK: SELECT COUNT(*) FROM business_projects p JOIN business_work_orders w ON w.project_id = p.project_id",
        "SQL-CHECK: select count(*) from business_projects where project_id = 'nope'",
        "SQL-CHECK: SELECT 1 FROM business_projects UNION SELECT 1 FROM business_projects",
        "SQL-CHECK: SELECT 1 FROM main.business_projects",
        "SQL-CHECK: SELECT 1 FROM (SELECT 1)",
        "SQL-CHECK: SELECT 1 -- FROM business_projects",
        "SQL-CHECK: SELECT 0",
        "SQL-CHECK: SELECT NULL",
        "SQL-CHECK: SELECT ''",
        "SQL-CHECK: SELECT 'text'",
        "SQL-CHECK: SELECT 1.5",
        "SQL-CHECK: SELECT 0.0",
        "SQL-CHECK: SELECT 1 WHERE 0",
        "SQL-CHECK: SELEKT 1",
        "SQL-CHECK: SELECT * FROM no_such_table",
        "SQL-CHECK: SELECT 1; SELECT 2",
        "SQL-CHECK: SELECT ?",
        "SQL-CHECK: DELETE FROM business_projects",
        "SQL-CHECK:",
        "sql-check: SELECT 1",
        "Sql-Check:SELECT 2 FROM business_projects",
        "  SQL-CHECK: SELECT 3  \nprose\nSQL-CHECK: SELECT 4",
        "TEST-CHECK: cmd: git --version\nSQL-CHECK: SELECT 5",
        "FOO-CHECK: x\nSQL-CHECK: SELECT 6",
        "prose\u{2028}SQL-CHECK: SELECT 7\rSQL-CHECK: SELECT 8",
        "SQL-CHECK: SELECT '\u{e9}\u{4e2d}'",
        // Tables come out sorted, whatever order the SQL names them in.
        "SQL-CHECK: SELECT 1 FROM business_work_orders w JOIN business_projects p ON 1 = 1",
    ];
    let mut asks = Vec::new();
    for symptom in symptoms {
        // The repository has no commit that names the work order.
        asks.push(asks_with(Some("src"), symptom));
    }
    // Without a root, or without a work order, there is nothing to ask git.
    asks.push(asks_with(
        None,
        "SQL-CHECK: SELECT COUNT(*) FROM business_projects",
    ));
    asks.push(ask(
        "detail",
        "SQL-CHECK: SELECT COUNT(*) FROM business_projects",
        json!({"root": "src"}),
    ));
    asks.push(ask(
        "detail",
        "SQL-CHECK: SELECT COUNT(*) FROM business_projects",
        json!({"root": "src", "wo": ""}),
    ));
    // A directory that is no repository has no commits to find.
    asks.push(asks_with(
        Some("plain"),
        "SQL-CHECK: SELECT COUNT(*) FROM business_projects",
    ));
    let want = check_reads(
        "symptom_detail_plain",
        &scenario(vec![
            seeded(),
            repo_steps("src", &["initial", "an unrelated change"]),
            vec![write_step("plain/x.txt", "not a repository\n")],
            asks,
        ]),
        door,
    );
    for step in &want {
        assert!(step["docs"][0]["details"].is_array(), "no refusal here");
        assert_eq!(
            step["python_diff_related"]
                .as_array()
                .map(|a| a.iter().all(Value::is_null)),
            Some(true)
        );
    }
    let entry = |i: usize, n: usize| want[i]["docs"][0]["details"][n].clone();
    assert_eq!(entry(2, 0)["trivially_true"], json!(true));
    assert_eq!(
        entry(4, 0)["tables"],
        json!(["business_projects", "business_work_orders"])
    );
    assert_eq!(entry(7, 0)["tables"], json!(["main"]));
    assert_eq!(entry(18, 0)["passed"], json!(false));
    assert!(entry(18, 0)["error"]
        .as_str()
        .unwrap()
        .contains("no such table"));
}

/// Where there are commits the diff decides `diff_related`, and the port refuses to guess:
/// a commit that names the work order, a branch named for it, an error from git itself.
#[test]
fn check_detail_refuses_exactly_when_python_had_a_diff_to_search() {
    let short = &WO[..8];
    let table_sql = "SQL-CHECK: SELECT COUNT(*) FROM business_projects";
    let other_sql = "SQL-CHECK: SELECT COUNT(*) FROM never_touched";
    let wo_extra = |root: &str| json!({"wo": WO, "root": root, "title": "WO-SYM-1 - a symptom"});
    let mut steps = seeded();

    // `named`: a commit whose message carries the work order id and whose diff names a table.
    steps.push(git_step("named", &["init", "-q"]));
    steps.push(write_step("named/db.sql", "-- reads business_projects\n"));
    steps.push(git_step("named", &["add", "-A"]));
    steps.push(git_step(
        "named",
        &[
            "commit",
            "-q",
            "-m",
            &format!("work on it\n\nWork-Order: {WO}"),
        ],
    ));
    // `titled`: found by the title token only.
    steps.extend(repo_steps("titled", &["WO-SYM-1 follow up"]));
    // `branched`: no message names it, but a branch is called for it.
    steps.extend(repo_steps("branched", &["initial", "second"]));
    steps.push(git_step(
        "branched",
        &["branch", &format!("feature/{short}-thing")],
    ));
    // `elsewhere`: a branch whose name does not hold the id.
    steps.extend(repo_steps("elsewhere", &["initial"]));
    steps.push(git_step("elsewhere", &["branch", "feature/other"]));
    // `merged`: the id only in the message of a commit on a side branch (`--all` sees it).
    steps.extend(repo_steps("side", &["initial"]));
    steps.push(git_step("side", &["checkout", "-q", "-b", "side-work"]));
    steps.push(write_step("side/g.txt", "side\n"));
    steps.push(git_step("side", &["add", "-A"]));
    steps.push(git_step(
        "side",
        &["commit", "-q", "-m", &format!("side work {short}")],
    ));
    steps.push(git_step("side", &["checkout", "-q", "-"]));

    let mut asks = Vec::new();
    for root in ["named", "titled", "branched", "elsewhere", "side"] {
        asks.push(ask("detail", table_sql, wo_extra(root)));
        asks.push(ask("detail", other_sql, wo_extra(root)));
        // No table to look for: no diff is needed, whatever git holds.
        asks.push(ask("detail", "SQL-CHECK: SELECT 1", wo_extra(root)));
        asks.push(ask("detail", "just prose", wo_extra(root)));
    }
    // A repository git cannot open: Python's answer is an error string with the OS's wording.
    asks.push(ask("detail", table_sql, wo_extra("missing")));
    asks.push(ask("detail", "SQL-CHECK: SELECT 1", wo_extra("missing")));
    let want = check_reads("symptom_detail_git", &scenario(vec![steps, asks]), door);

    let refused: Vec<bool> = want
        .iter()
        .map(|s| s["docs"][0]["refused"] == json!(true))
        .collect();
    // named, titled, branched, side hold a diff; elsewhere holds none; `missing` cannot run git.
    let expect = |has_diff: bool| [has_diff, has_diff, false, false];
    let mut expected: Vec<bool> = Vec::new();
    for has_diff in [true, true, true, false, true] {
        expected.extend(expect(has_diff));
    }
    expected.extend([true, false]);
    assert_eq!(refused, expected);
    // Python really computed a True and a False, so the refusal is not hiding one answer.
    let related: Vec<&Value> = want
        .iter()
        .flat_map(|s| s["python_diff_related"].as_array().into_iter().flatten())
        .collect();
    assert!(related.contains(&&json!(true)), "{related:?}");
    assert!(related.contains(&&json!(false)), "{related:?}");
}
