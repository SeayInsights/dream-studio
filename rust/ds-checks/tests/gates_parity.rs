//! Parity between the executing close gates in Python and `ds_checks::gates`.
//!
//! One head-schema database holds a set of work orders chosen to reach each branch of the
//! `executable_ac` and `all_tests_pass` verdicts: every check passing, failing, more than five
//! failing, none registered (attested and not), tasks carried to another work order, checks that
//! could not be run at all (alone, and with a real failure), the delivered-state hint with no
//! boundary, a boundary in a directory that is not a repository, and a boundary in a repository
//! whose HEAD moved. Python's `_run_ac_gate` and `run_gate_check("all_tests_pass")` (project root
//! resolution replaced by the root named here, telemetry off) and the port are run on each and
//! compared: the failure list and executed count, and the verdict and its wording.

mod common;

use std::path::Path;

use common::{cmd_python, has_pytest, head_db, py, usable_python};
use ds_checks::{all_tests_pass, executable_ac, Options};
use rusqlite::{params, Connection};
use serde_json::{json, Value};

const PY_GATES: &str = r#"
import json, sqlite3, sys
from pathlib import Path
import core.work_orders.verify as verify
import core.work_orders.verify_executor as ve
from core.work_orders import close_gates as cg
ve._emit_validation_result_event = lambda check: None
ve._TEST_CHECK_TIMEOUT = 120
# Who ran a check is compared only by the Python close; the Rust close declines every work
# order that registers a TEST-CHECK, so this parity covers the checks themselves.
cg.refusals_for = lambda *a, **k: []
spec = json.load(open(sys.argv[1], encoding="utf-8"))
db = Path(spec["db"])
out = {}
for wo, root in spec["roots"].items():
    verify.resolve_project_root = lambda w, d, r=root: (Path(r) if r else None)
    conn = sqlite3.connect(str(db))
    stats = {}
    failures = cg._run_ac_gate(conn, work_order_id=wo, db_path=db, stats=stats)
    ok, reason = cg.run_gate_check(
        "all_tests_pass", planning_root=Path("/nonexistent"), work_order_id=wo,
        project_id="p", conn=conn, db_path=db)
    conn.close()
    out[wo] = {"failures": failures, "executed": stats["test_checks_executed"],
               "passed": ok, "reason": reason}
sys.stdout.reconfigure(encoding="utf-8")
print(json.dumps(out, ensure_ascii=False))
"#;

struct Seed<'a> {
    conn: &'a Connection,
}

impl Seed<'_> {
    fn wo(&self, id: &str) {
        self.conn
            .execute(
                "INSERT INTO business_work_orders (work_order_id, project_id, title, status, \
                 created_at, work_order_type) VALUES (?, 'p', ?, 'in_progress', \
                 '2026-12-01T10:00:00+00:00', 'infrastructure')",
                params![id, format!("title of {id}")],
            )
            .unwrap();
    }
    fn task(&self, wo: &str, n: u32, ac: &str) -> String {
        let id = format!("{wo}-t{n}");
        let stamp = format!("2026-12-01T00:00:{n:02}Z");
        self.conn
            .execute(
                "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, \
                 description, status, created_at, updated_at, acceptance_criteria) \
                 VALUES (?, ?, 'p', ?, 'd', 'pending', ?, ?, ?)",
                params![id, wo, format!("task {n} of {wo}"), stamp, stamp, ac],
            )
            .unwrap();
        id
    }
    fn artifact(&self, wo: &str, kind: &str, key: &str, content: &str) {
        self.conn
            .execute(
                "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, \
                 content) VALUES (?, ?, ?, ?)",
                params![wo, kind, key, content],
            )
            .unwrap();
    }
}

fn git(dir: &Path, args: &[&str]) -> bool {
    ds_golden::hermetic::command("git")
        .current_dir(dir)
        .args(["-c", "user.name=t", "-c", "user.email=t@example.com"])
        .args(args)
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false)
}

#[test]
fn the_executing_gates_match_python() {
    let Some(exe) = usable_python() else { return };
    let pytest = has_pytest(&exe);
    if !pytest {
        eprintln!("note: {exe} has no pytest; the unaddressed scenarios did not run");
    }
    let dir = tempfile::tempdir().unwrap();
    let db = head_db(dir.path());
    let p = cmd_python(&exe);
    let ok = format!("TEST-CHECK: cmd: {p} -c \"print('fine')\"");
    let bad = format!("TEST-CHECK: cmd: {p} -c \"import sys; sys.exit(7)\"");

    let plain = tempfile::tempdir().unwrap();
    let repo = tempfile::tempdir().unwrap();
    let have_git = git(repo.path(), &["init", "-q"])
        && git(
            repo.path(),
            &["commit", "-q", "--allow-empty", "-m", "first"],
        );
    if !have_git {
        eprintln!("note: no usable git; the repository hint scenario did not run");
    }

    let mut roots = serde_json::Map::new();
    {
        let conn = Connection::open(&db).unwrap();
        conn.pragma_update(None, "foreign_keys", "OFF").unwrap();
        let s = Seed { conn: &conn };
        let mut add = |id: &str, root: Option<&Path>| {
            s.wo(id);
            roots.insert(id.into(), json!(root.map(|r| r.to_str().unwrap())));
        };

        add("pass", Some(plain.path()));
        s.task("pass", 1, "SQL-CHECK: SELECT 1 WHERE 1 = 1");
        s.task("pass", 2, &ok);

        add("fail", Some(plain.path()));
        s.task("fail", 1, "SQL-CHECK: SELECT 1 WHERE 1 = 0");
        s.task("fail", 2, &bad);
        s.task("fail", 3, &ok);

        add("many", Some(plain.path()));
        for n in 1..=7 {
            s.task("many", n, "SQL-CHECK: SELECT 0");
        }
        s.task("many", 8, &bad);

        // Exactly one more than the five a verdict lists.
        add("six", Some(plain.path()));
        for n in 1..=6 {
            s.task("six", n, "SQL-CHECK: SELECT 0");
        }

        // A TEST-CHECK that is registered and never started is not an executed one.
        add("not-executed", Some(plain.path()));
        s.task("not-executed", 1, &ok);
        s.task("not-executed", 2, "TEST-CHECK: cmd:");

        add("none", Some(plain.path()));
        s.task("none", 1, "just prose, no check");

        add("attested", Some(plain.path()));
        s.task("attested", 1, "prose only");
        s.artifact(
            "attested",
            "review_verdict",
            "",
            r#"{"passed": true, "certification_basis": "operator_attested"}"#,
        );

        add("not-attested", Some(plain.path()));
        s.artifact(
            "not-attested",
            "review_verdict",
            "",
            r#"{"passed": false, "certification_basis": "operator_attested"}"#,
        );

        add("carried", Some(plain.path()));
        let moved = s.task("carried", 1, "SQL-CHECK: SELECT 0");
        s.task("carried", 2, "SQL-CHECK: SELECT 1");
        s.artifact(
            "carried",
            "report",
            "carry_over",
            &json!({"moved": [{"from_task_id": moved}]}).to_string(),
        );

        add("all-carried", Some(plain.path()));
        let only = s.task("all-carried", 1, "SQL-CHECK: SELECT 0");
        s.artifact(
            "all-carried",
            "report",
            "carry_over",
            &json!({"moved": [{"from_task_id": only}]}).to_string(),
        );

        add("sql-only", Some(plain.path()));
        s.task("sql-only", 1, "SQL-CHECK: SELECT 1");

        add("unknown", Some(plain.path()));
        s.task("unknown", 1, "PERF-CHECK: fast\nSQL-CHECK: SELECT 1");
        s.task("unknown", 2, &ok);

        add("no-root", None);
        s.task("no-root", 1, &ok);

        if pytest {
            let miss = "TEST-CHECK: tests/does_not_exist.py::test_x";
            add("unaddressed", Some(plain.path()));
            s.task("unaddressed", 1, miss);
            s.task("unaddressed", 2, "TEST-CHECK: tests/also_missing.py");

            add("unaddressed-boundary", Some(plain.path()));
            s.task("unaddressed-boundary", 1, miss);
            s.artifact(
                "unaddressed-boundary",
                "report",
                "delivery_boundary",
                r#"{"start_commit": "0123456789abcdef"}"#,
            );

            add("unaddressed-no-start", Some(plain.path()));
            s.task("unaddressed-no-start", 1, miss);
            s.artifact(
                "unaddressed-no-start",
                "report",
                "delivery_boundary",
                r#"{"start_commit": null}"#,
            );

            add("mixed", Some(plain.path()));
            s.task("mixed", 1, miss);
            s.task("mixed", 2, &bad);

            if have_git {
                // The checkout is where the work began: nothing to say.
                let head = ds_golden::hermetic::command("git")
                    .current_dir(repo.path())
                    .args(["rev-parse", "HEAD"])
                    .output()
                    .unwrap();
                let head = String::from_utf8(head.stdout).unwrap().trim().to_string();
                add("unaddressed-git-same", Some(repo.path()));
                s.task("unaddressed-git-same", 1, miss);
                s.artifact(
                    "unaddressed-git-same",
                    "report",
                    "delivery_boundary",
                    &json!({ "start_commit": head }).to_string(),
                );

                add("unaddressed-git", Some(repo.path()));
                s.task("unaddressed-git", 1, miss);
                s.artifact(
                    "unaddressed-git",
                    "report",
                    "delivery_boundary",
                    r#"{"start_commit": "fedcba9876543210fedcba"}"#,
                );
            }
        }
    }

    let spec = json!({"db": db.to_str().unwrap(), "roots": roots});
    let spec_path = dir.path().join("spec.json");
    std::fs::write(&spec_path, spec.to_string()).unwrap();
    let python: Value = serde_json::from_str(
        py(&exe, PY_GATES, &[spec_path.to_str().unwrap()])
            .unwrap()
            .trim(),
    )
    .unwrap();

    let conn = Connection::open(&db).unwrap();
    let opts = Options {
        python: exe.clone(),
        timeout: std::time::Duration::from_secs(120),
    };
    let mut seen_pass = false;
    let mut seen_fail = false;
    for (wo, root) in &roots {
        let root = root.as_str().map(Path::new);
        let ac = executable_ac(&conn, wo, &db, root, &opts).unwrap();
        let (passed, reason) = all_tests_pass(&conn, wo, &db, root, &opts).unwrap();
        let got = json!({
            "failures": ac.failures,
            "executed": ac.test_checks_executed,
            "passed": passed,
            "reason": reason,
        });
        assert_eq!(got, python[wo.as_str()], "work order {wo}");
        seen_pass |= passed;
        seen_fail |= !passed;
    }
    assert!(seen_pass && seen_fail, "both verdicts occur");
    // The wording that matters is reached, not merely equal on both sides.
    let reason = |wo: &str| python[wo]["reason"].as_str().unwrap().to_string();
    assert!(
        reason("fail").contains("2 TEST-CHECK(s) failed")
            || reason("fail").contains("1 TEST-CHECK(s) failed")
    );
    assert!(python["many"]["failures"].as_array().unwrap().len() == 6);
    assert_eq!(python["six"]["failures"].as_array().unwrap().len(), 6);
    assert!(python["six"]["failures"][5]
        .as_str()
        .unwrap()
        .contains("and 1 more"));
    assert_eq!(python["not-executed"]["executed"], 1);
    assert!(python["none"]["failures"][0]
        .as_str()
        .unwrap()
        .contains("no executable checks"));
    assert_eq!(python["attested"]["failures"], json!([]));
    assert!(python["all-carried"]["failures"][0]
        .as_str()
        .unwrap()
        .contains("no executable checks"));
    if pytest {
        assert!(reason("unaddressed").contains("UNVERIFIED"));
        assert!(reason("unaddressed").contains("No delivery boundary was recorded"));
        assert!(!reason("unaddressed-boundary").contains("No delivery boundary"));
        assert!(reason("mixed").contains("misaddressed rather than failing"));
        if have_git {
            assert!(reason("unaddressed-git").contains("This work order began at fedcba98"));
            assert!(!reason("unaddressed-git-same").contains("This work order began"));
        }
    }
}
