//! Parity between Python's executing close gates (`close_gates.run_gate_check` with
//! `run_checks=True`, and `_evaluate_gates`) and `ds_authority::close_exec`.
//!
//! One head-schema database and one `.planning` directory are seeded with a work order per
//! case, chosen so that every gate, every failure sentence and every way an artifact can be
//! stored (the authority, the disk, neither) is reached; the work order's creation date is
//! varied across the two cutovers (ratification, provenance). Git is a scripted answer, and
//! the TEST-CHECK run is a scripted pass or failure (see `tools/exec_reference.py`). Python's
//! answer, the questions put to git and the number of test runs are compared with the port's
//! as whole documents. The Python answers are frozen in `tests/golden/close_exec.json`
//! (`rust/tools/regen-golden.sh` re-records them).

use std::cell::{Cell, RefCell};
use std::collections::HashMap;
use std::path::Path;

use ds_authority::artifacts::set_wo_artifact;
use ds_authority::close_exec::{evaluate_gates, run_gate_check, GateEnv};
use ds_authority::close_review::CommitProbe;
use ds_golden::{assert_same, golden, rust_bootstrap};
use rusqlite::types::Value as Sql;
use rusqlite::{params, Connection};
use serde_json::{json, Map, Value};

const REFERENCE: &str = include_str!("../tools/exec_reference.py");

const SHA: &str = "0123456789abcdef0123456789abcdef01234567";
const OLD: &str = "2026-01-15T10:00:00+00:00";
const MID: &str = "2026-08-10T10:00:00+00:00";
const NEW: &str = "2026-12-01T10:00:00+00:00";

/// A stored envelope around `content`.
fn env(generator: &str, sha: Value, content: &str) -> String {
    json!({
        "__ds_envelope__": 1,
        "generator": generator,
        "created_at": NEW,
        "head_commit_sha": sha,
        "content": content,
    })
    .to_string()
}

fn enveloped(content: &str) -> String {
    env("test", json!(SHA), content)
}

struct B(Map<String, Value>);

impl B {
    fn new(id: &str, mode: &str) -> B {
        let mut m = Map::new();
        m.insert("id".into(), json!(id));
        m.insert("mode".into(), json!(mode));
        m.insert("created".into(), json!(NEW));
        m.insert("project".into(), json!("p"));
        m.insert("title".into(), json!("WO-X - a title"));
        m.insert("probe".into(), json!([]));
        m.insert("tests".into(), json!("pass"));
        m.insert("artifacts".into(), json!({}));
        m.insert("files".into(), json!({}));
        m.insert("files_hex".into(), json!({}));
        B(m)
    }
    fn set(mut self, k: &str, v: Value) -> B {
        self.0.insert(k.into(), v);
        self
    }
    fn gate(self, g: &str) -> B {
        self.set("gate", json!(g))
    }
    fn created(self, c: Option<&str>) -> B {
        self.set("created", json!(c))
    }
    fn probe(self, p: Value) -> B {
        self.set("probe", p)
    }
    fn art(mut self, kind: &str, db: Option<String>, disk: Option<String>) -> B {
        self.0["artifacts"]
            .as_object_mut()
            .unwrap()
            .insert(kind.into(), json!({"db": db, "disk": disk}));
        self
    }
    fn file(mut self, name: &str, text: &str) -> B {
        self.0["files"]
            .as_object_mut()
            .unwrap()
            .insert(name.into(), json!(text));
        self
    }
    fn file_hex(mut self, name: &str, hex: &str) -> B {
        self.0["files_hex"]
            .as_object_mut()
            .unwrap()
            .insert(name.into(), json!(hex));
        self
    }
    fn done(self) -> Value {
        Value::Object(self.0)
    }
}

fn gate_case(id: &str, gate: &str) -> B {
    B::new(id, "gate").gate(gate)
}

fn cases() -> Vec<Value> {
    let mut c: Vec<Value> = Vec::new();
    let ratified = "# Spec\nStatus: Ratified\n";
    let draft = "# Spec\nStatus: Draft\n";

    // api_contract_exists
    let g = "api_contract_exists";
    c.push(gate_case("ac-none", g).done());
    c.push(gate_case("ac-none-old", g).created(Some(OLD)).done());
    c.push(
        gate_case("ac-bare-old", g)
            .created(Some(OLD))
            .art("api_contract", Some(draft.into()), None)
            .done(),
    );
    c.push(
        gate_case("ac-bare-null-created", g)
            .created(None)
            .art("api_contract", Some(draft.into()), None)
            .done(),
    );
    c.push(
        gate_case("ac-bare-new", g)
            .art("api_contract", Some(ratified.into()), None)
            .done(),
    );
    c.push(
        gate_case("ac-bare-mid-draft", g)
            .created(Some(MID))
            .art("api_contract", Some(draft.into()), None)
            .done(),
    );
    c.push(
        gate_case("ac-bare-mid-ratified", g)
            .created(Some(MID))
            .art("api_contract", Some(ratified.into()), None)
            .done(),
    );
    c.push(
        gate_case("ac-env-ratified", g)
            .art("api_contract", Some(enveloped(ratified)), None)
            .done(),
    );
    c.push(
        gate_case("ac-env-draft", g)
            .art("api_contract", Some(enveloped(draft)), None)
            .done(),
    );
    c.push(
        gate_case("ac-env-nostatus", g)
            .art("api_contract", Some(enveloped("# no status here\n")), None)
            .done(),
    );
    c.push(
        gate_case("ac-env-stale", g)
            .art("api_contract", Some(enveloped(ratified)), None)
            .probe(json!(["aaaaaaaaaaaaaaaa", "bbbb"]))
            .done(),
    );
    c.push(
        gate_case("ac-env-unknown-probe", g)
            .art("api_contract", Some(enveloped(ratified)), None)
            .probe(Value::Null)
            .done(),
    );
    c.push(
        gate_case("ac-disk-env", g)
            .art("api_contract", None, Some(enveloped(ratified)))
            .done(),
    );
    c.push(
        gate_case("ac-disk-bare-new", g)
            .art("api_contract", None, Some(ratified.into()))
            .done(),
    );
    c.push(
        gate_case("ac-db-over-disk", g)
            .art(
                "api_contract",
                Some(enveloped(ratified)),
                Some(enveloped(draft)),
            )
            .done(),
    );

    // api_contract_and_security_review
    let g = "api_contract_and_security_review";
    c.push(gate_case("acsr-none", g).done());
    c.push(
        gate_case("acsr-draft", g)
            .art("api_contract", Some(draft.into()), None)
            .done(),
    );
    c.push(
        gate_case("acsr-no-scan", g)
            .created(Some(OLD))
            .art("api_contract", Some(draft.into()), None)
            .done(),
    );
    c.push(
        gate_case("acsr-ok", g)
            .art("api_contract", Some(ratified.into()), None)
            .art("security_scan", Some("clean".into()), None)
            .done(),
    );
    c.push(
        gate_case("acsr-scan-disk", g)
            .art("api_contract", None, Some(ratified.into()))
            .art("security_scan", None, Some("clean".into()))
            .done(),
    );

    // security_scan
    let g = "security_scan";
    c.push(gate_case("ss-none", g).done());
    c.push(
        gate_case("ss-bare-old", g)
            .created(Some(OLD))
            .art("security_scan", Some("all clear".into()), None)
            .done(),
    );
    c.push(
        gate_case("ss-bare-new", g)
            .art("security_scan", Some("all clear".into()), None)
            .done(),
    );
    c.push(
        gate_case("ss-env-clean", g)
            .art("security_scan", Some(enveloped("no findings")), None)
            .done(),
    );
    for (id, text) in [
        ("ss-blocked-line", "Result\nBLOCKED\n"),
        ("ss-blocked-colon", "an issue BLOCKED: yes"),
        ("ss-blocked-status", "Status: BLOCKED"),
        ("ss-blocked-verdict", "- verdict (final): blocked"),
        ("ss-not-blocked", "unblocked and not BLOCKED by anything"),
        ("ss-bullet-blocked", "  - BLOCKED"),
    ] {
        c.push(
            gate_case(id, g)
                .art("security_scan", Some(enveloped(text)), None)
                .done(),
        );
    }
    c.push(
        gate_case("ss-stale", g)
            .art("security_scan", Some(enveloped("fine")), None)
            .probe(json!(["f00dfeedf00dfeed"]))
            .done(),
    );
    c.push(
        gate_case("ss-unknown-probe", g)
            .art("security_scan", Some(enveloped("fine")), None)
            .probe(Value::Null)
            .done(),
    );
    c.push(
        gate_case("ss-disk", g)
            .art("security_scan", None, Some(enveloped("fine")))
            .done(),
    );
    c.push(
        gate_case("ss-env-no-sha", g)
            .art(
                "security_scan",
                Some(env("test", Value::Null, "fine")),
                None,
            )
            .probe(json!(["would-be-stale"]))
            .done(),
    );

    // spec_approved, game_validate
    for (gate, file) in [
        ("spec_approved", "spec.md"),
        ("game_validate", "game-validate.md"),
    ] {
        c.push(gate_case(&format!("{gate}-absent"), gate).done());
        c.push(
            gate_case(&format!("{gate}-present"), gate)
                .file(file, "")
                .done(),
        );
    }

    // design_critique
    let g = "design_critique";
    c.push(gate_case("dc-absent", g).done());
    c.push(
        gate_case("dc-bare-new", g)
            .file("design-critique.md", "Score: 4/5")
            .done(),
    );
    c.push(
        gate_case("dc-bare-old", g)
            .created(Some(OLD))
            .file("design-critique.md", "Score: 4/5")
            .done(),
    );
    c.push(
        gate_case("dc-bare-null-created", g)
            .created(None)
            .file("design-critique.md", "Score: 2/5")
            .done(),
    );
    for (id, text) in [
        ("dc-2-5", "Score: 2/5"),
        ("dc-3-5", "Score: 3/5"),
        ("dc-10-10", "Score:10/10"),
        ("dc-0-5", "Score: 0/5"),
        ("dc-leading-zeros", "Score: 002/5"),
        ("dc-arabic-3", "Score: \u{663}/\u{665}"),
        ("dc-arabic-2", "Score: \u{662}/\u{665}"),
        ("dc-fullwidth-2", "Score:\u{ff12}/\u{ff15}"),
        ("dc-ideographic-space", "Score:\u{3000}3/5"),
        ("dc-no-score", "great work"),
        ("dc-empty", ""),
        ("dc-lowercase", "score: 4/5"),
        ("dc-no-slash", "Score: 4 of 5"),
        ("dc-second-match", "Score: x/y\nScore: 1/2\nScore: 5/5"),
        ("dc-huge", "Score: 99999999999999999999999999/1"),
        ("dc-superscript", "Score: \u{b2}/5"),
    ] {
        c.push(
            gate_case(id, g)
                .file("design-critique.md", &enveloped(text))
                .done(),
        );
    }
    c.push(
        gate_case("dc-generator-mentions-a-score", g)
            .file(
                "design-critique.md",
                &env("Score: 1/1", json!(SHA), "Score: 5/5"),
            )
            .done(),
    );
    c.push(
        gate_case("dc-newlines-after-colon", g)
            .file("design-critique.md", &enveloped("Score:\n\n 5/5"))
            .done(),
    );
    c.push(
        gate_case("dc-4301-digits", g)
            .file(
                "design-critique.md",
                &enveloped(&format!("Score: {}/1", "7".repeat(4301))),
            )
            .done(),
    );
    c.push(
        gate_case("dc-4300-digits", g)
            .file(
                "design-critique.md",
                &enveloped(&format!("Score: {}/1", "7".repeat(4300))),
            )
            .done(),
    );
    c.push(
        gate_case("dc-stale", g)
            .file("design-critique.md", &enveloped("Score: 4/5"))
            .probe(json!(["abcdefabcdefabcdef"]))
            .done(),
    );
    c.push(
        gate_case("dc-crlf", g)
            .file("design-critique.md", &enveloped("x\r\nScore: 2/5\r\n"))
            .done(),
    );

    // anti_slop_passed
    let g = "anti_slop_passed";
    c.push(gate_case("as-absent", g).done());
    for (id, text) in [
        ("as-passed", "lint: PASSED"),
        ("as-blocked", "lint: BLOCKED"),
        ("as-both", "PASSED then BLOCKED"),
        ("as-neither", "nothing"),
        ("as-lower-blocked", "blocked by the linter"),
        ("as-lower-passed", "passed"),
        ("as-long-s", "pa\u{17f}\u{17f}ed"),
        ("as-sharp-s", "pa\u{df}ed"),
        ("as-empty", ""),
    ] {
        c.push(gate_case(id, g).file("lint-results.md", text).done());
    }
    c.push(
        gate_case("as-bad-utf8", g)
            .file_hex("lint-results.md", "fffe")
            .done(),
    );

    // independent_review_passed
    let g = "independent_review_passed";
    c.push(gate_case("irp-absent", g).done());
    for (id, text) in [
        ("irp-pass", "VERDICT: PASS"),
        ("irp-pass-nospace", "verdict:pass"),
        ("irp-pass-space-colon", "Verdict : Pass"),
        ("irp-pass-newline", "Verdict:\n PASS"),
        ("irp-pass-tab", "VERDICT\t:\tPASS"),
        ("irp-fail", "VERDICT: FAIL"),
        ("irp-passing", "VERDICT: PASSING"),
        ("irp-dotless", "verd\u{131}ct: pa\u{17f}s"),
        ("irp-dotted-capital", "VERD\u{130}CT: PASS"),
        ("irp-none", "all fine"),
        ("irp-no-colon", "VERDICT PASS"),
        ("irp-empty", ""),
    ] {
        c.push(gate_case(id, g).file("independent-review.md", text).done());
    }

    // independent_review (the close-time gate; its own parity test covers the verdict shapes)
    let g = "independent_review";
    let verdict = json!({"passed": true, "summary": "fine"}).to_string();
    c.push(gate_case("ir-none", g).done());
    c.push(
        gate_case("ir-fresh", g)
            .art("review_verdict", Some(enveloped(&verdict)), None)
            .done(),
    );
    c.push(
        gate_case("ir-stale", g)
            .art("review_verdict", Some(enveloped(&verdict)), None)
            .probe(json!(["1234567890abcdef"]))
            .done(),
    );
    c.push(
        gate_case("ir-disk", g)
            .art("review_verdict", None, Some(enveloped(&verdict)))
            .done(),
    );

    // all_tests_pass
    c.push(gate_case("atp-pass", "all_tests_pass").done());
    c.push(
        gate_case("atp-fail", "all_tests_pass")
            .set("tests", json!("fail"))
            .done(),
    );

    // names Python does not know, and empty names
    c.push(gate_case("unknown", "bogus_gate").done());
    c.push(gate_case("unknown-padded", " security_scan").done());
    c.push(gate_case("unknown-case", "Security_Scan").done());
    c.push(gate_case("empty-name", "").done());

    // design_brief_locked
    let g = "design_brief_locked";
    c.push(gate_case("db-none", g).set("project", json!("pn")).done());
    c.push(
        gate_case("db-null-project", g)
            .set("project", Value::Null)
            .done(),
    );
    c.push(gate_case("db-locked", g).set("project", json!("pl")).done());
    c.push(gate_case("db-stale", g).set("project", json!("ps")).done());
    c.push(
        gate_case("db-draft-newer", g)
            .set("project", json!("pd"))
            .done(),
    );
    c.push(
        gate_case("db-reviewed", g)
            .set("project", json!("pr"))
            .done(),
    );

    // _evaluate_gates
    let ev = |id: &str, pre: Option<&str>, post: Option<&str>| {
        B::new(id, "eval")
            .set("pre", json!(pre))
            .set("post", json!(post))
    };
    c.push(ev("ev-none", None, None).done());
    c.push(ev("ev-empty", Some(""), Some("")).done());
    c.push(
        ev(
            "ev-mixed",
            Some("spec_approved|all_tests_pass"),
            Some("game_validate||independent_review_passed"),
        )
        .file("game-validate.md", "")
        .set("tests", json!("fail"))
        .done(),
    );
    c.push(
        ev("ev-order", Some("bogus_a"), Some("security_scan|bogus_b"))
            .art("security_scan", Some(enveloped("BLOCKED")), None)
            .done(),
    );
    c.push(
        ev("ev-twice", Some("all_tests_pass|all_tests_pass"), None)
            .set("tests", json!("fail"))
            .done(),
    );
    c.push(
        ev("ev-all-pass", Some("spec_approved"), Some("game_validate"))
            .file("spec.md", "")
            .file("game-validate.md", "")
            .done(),
    );
    c.push(ev("ev-trailing", Some("spec_approved|"), None).done());
    c.push(ev("ev-padded", Some(" spec_approved"), Some("game_validate ")).done());
    c
}

fn seed(conn: &Connection, planning: &Path, cases: &[Value]) {
    conn.pragma_update(None, "foreign_keys", "OFF").unwrap();
    for case in cases {
        let id = case["id"].as_str().unwrap();
        conn.execute(
            "INSERT INTO business_work_orders (work_order_id, project_id, title, status, \
             created_at, work_order_type) VALUES (?, ?, ?, 'pushed', ?, 'infrastructure')",
            params![
                id,
                case["project"].as_str(),
                case["title"].as_str(),
                case["created"].as_str()
            ],
        )
        .unwrap();
        for (kind, stores) in case["artifacts"].as_object().unwrap() {
            if let Some(text) = stores["db"].as_str() {
                assert!(set_wo_artifact(conn, id, kind, text, "", "t", None).unwrap());
            }
            if let Some(text) = stores["disk"].as_str() {
                let name = ds_authority::artifacts::kind_filename(kind).unwrap();
                write(planning, id, name, text.as_bytes());
            }
        }
        for (name, text) in case["files"].as_object().unwrap() {
            write(planning, id, name, text.as_str().unwrap().as_bytes());
        }
        for (name, hex) in case["files_hex"].as_object().unwrap() {
            let hex = hex.as_str().unwrap();
            let bytes: Vec<u8> = (0..hex.len() / 2)
                .map(|i| u8::from_str_radix(&hex[2 * i..2 * i + 2], 16).unwrap())
                .collect();
            write(planning, id, name, &bytes);
        }
    }
    // design_brief_locked and its currency.
    let brief = |id: &str, project: &str, status: &str, created: &str, updated: &str| {
        conn.execute(
            "INSERT INTO business_design_briefs (brief_id, project_id, status, created_at, \
             updated_at) VALUES (?, ?, ?, ?, ?)",
            params![id, project, status, created, updated],
        )
        .unwrap();
    };
    let closed = |id: &str, ty: &str, project: &str, at: &str| {
        conn.execute(
            "INSERT INTO business_work_orders (work_order_id, project_id, title, status, \
             created_at, closed_at, work_order_type) VALUES (?, ?, 'closed one', 'closed', ?, ?, ?)",
            params![id, project, OLD, at, ty],
        )
        .unwrap();
    };
    brief(
        "b-l",
        "pl",
        "locked",
        "2026-03-01T00:00:00Z",
        "2026-03-02T00:00:00Z",
    );
    brief(
        "b-s",
        "ps",
        "locked",
        "2026-03-01T00:00:00Z",
        "2026-03-02T00:00:00Z",
    );
    closed("moved-1", "ui_page", "ps", "2026-04-01T00:00:00Z");
    brief(
        "b-d1",
        "pd",
        "locked",
        "2026-03-01T00:00:00Z",
        "2026-03-02T00:00:00Z",
    );
    brief(
        "b-d2",
        "pd",
        "draft",
        "2026-04-01T00:00:00Z",
        "2026-04-01T00:00:00Z",
    );
    brief(
        "b-r",
        "pr",
        "locked",
        "2026-03-01T00:00:00Z",
        "2026-03-02T00:00:00Z",
    );
    closed("moved-2", "ui_component", "pr", "2026-04-01T00:00:00Z");
    conn.execute(
        "INSERT INTO ds_config (key, value) VALUES ('runtime.brief_reviewed_no_change.pr', ?)",
        [json!({"reviewed_at": "2026-05-01T00:00:00Z"}).to_string()],
    )
    .unwrap();
}

fn write(planning: &Path, wo: &str, name: &str, bytes: &[u8]) {
    let dir = planning.join("work-orders").join(wo);
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join(name), bytes).unwrap();
}

struct Scripted {
    answers: HashMap<String, Option<Vec<String>>>,
    calls: RefCell<Vec<Value>>,
}

impl CommitProbe for Scripted {
    fn wo_commits_after(
        &self,
        sha: &str,
        work_order_id: &str,
        title: Option<&str>,
    ) -> Option<Vec<String>> {
        self.calls
            .borrow_mut()
            .push(json!([sha, work_order_id, title]));
        self.answers.get(work_order_id).cloned().flatten()
    }
}

fn port_answers(conn: &Connection, planning: &Path, cases: &[Value]) -> Value {
    let mut answers = HashMap::new();
    for case in cases {
        let list = case["probe"].as_array().map(|a| {
            a.iter()
                .map(|s| s.as_str().unwrap().to_string())
                .collect::<Vec<_>>()
        });
        answers.insert(case["id"].as_str().unwrap().to_string(), list);
    }
    let probe = Scripted {
        answers,
        calls: RefCell::new(Vec::new()),
    };
    let staling: Vec<String> = ["saas_feature", "ui_component", "ui_page"]
        .iter()
        .map(|s| s.to_string())
        .collect();
    let env = GateEnv {
        conn,
        planning_root: planning,
        probe: &probe,
        staling_types: &staling,
    };
    let mut out = Map::new();
    for case in cases {
        let id = case["id"].as_str().unwrap();
        probe.calls.borrow_mut().clear();
        let runs = Cell::new(0);
        let tests = case["tests"].as_str().unwrap().to_string();
        let mut closure = || {
            runs.set(runs.get() + 1);
            Ok(if tests == "pass" {
                (true, String::new())
            } else {
                (
                    false,
                    "all_tests_pass: 1 TEST-CHECK(s) failed \u{2014} boom".to_string(),
                )
            })
        };
        let project = match case["project"].as_str() {
            Some(p) => Sql::Text(p.to_string()),
            None => Sql::Null,
        };
        let outcome = if case["mode"] == "gate" {
            match run_gate_check(
                &env,
                case["gate"].as_str().unwrap(),
                id,
                &project,
                &mut closure,
            ) {
                Ok((ok, reason)) => json!([ok, reason]),
                Err(_) => json!({"__error__": "error"}),
            }
        } else {
            match evaluate_gates(
                &env,
                case["pre"].as_str(),
                case["post"].as_str(),
                id,
                &project,
                &mut closure,
            ) {
                Ok(failures) => json!(failures),
                Err(_) => json!({"__error__": "error"}),
            }
        };
        out.insert(
            id.to_string(),
            json!({"outcome": outcome, "probe_calls": probe.calls.borrow().clone(),
                   "test_runs": runs.get()}),
        );
    }
    Value::Object(out)
}

#[test]
fn the_executing_close_gates_match_python() {
    let cases = cases();
    let inputs = json!({ "cases": cases });
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("studio.db");
    let planning = dir.path().join("planning");
    rust_bootstrap(&db);
    let conn = Connection::open(&db).unwrap();
    seed(&conn, &planning, &cases);
    let scenario_file = dir.path().join("scenario.json");
    std::fs::write(&scenario_file, serde_json::to_vec(&inputs).unwrap()).unwrap();

    let mut want = golden(env!("CARGO_MANIFEST_DIR"), "close_exec", &inputs, |py| {
        serde_json::from_str(&py.run(
            REFERENCE,
            &[
                db.to_str().unwrap(),
                planning.to_str().unwrap(),
                scenario_file.to_str().unwrap(),
            ],
        ))
        .unwrap()
    });
    for (_, v) in want.as_object_mut().unwrap() {
        if let Some(o) = v["outcome"].as_object_mut() {
            if o.contains_key("__error__") {
                o.insert("__error__".into(), json!("error"));
            }
        }
    }

    let got = port_answers(&conn, &planning, &cases);
    assert_same(&got, &want, "close_exec");
    assert_eq!(
        serde_json::to_string(&got).unwrap(),
        serde_json::to_string(&want).unwrap(),
        "key order or number spelling differs"
    );

    // The scenario has to reach each branch, or an unreached one could be lost.
    let reasons: Vec<String> = want
        .as_object()
        .unwrap()
        .values()
        .flat_map(|g| match &g["outcome"] {
            Value::Array(a) if a.len() == 2 && a[1].is_string() => {
                vec![a[1].as_str().unwrap().to_string()]
            }
            Value::Array(a) => a
                .iter()
                .filter_map(|s| s.as_str().map(str::to_string))
                .collect(),
            _ => vec![],
        })
        .collect();
    for needle in [
        "api-contract.md not found",
        "lacks a provenance envelope",
        "is stale",
        "is not Ratified (status=draft)",
        "is not Ratified (status=missing)",
        "security-scan.md not found",
        "reports a BLOCKED finding",
        "spec.md not found",
        "game-validate.md not found",
        "design-critique.md not found",
        "score 2 is below minimum 3",
        "no 'Score: N/M' found",
        "lint-results.md not found",
        "lint-results.md contains BLOCKED",
        "lint-results.md does not contain PASSED",
        "independent-review.md not found",
        "does not contain 'VERDICT: PASS'",
        "review-verdict.json not found",
        "unrecognised gate",
        "no locked design brief found",
        "UI-class work order(s) closed after",
        "TEST-CHECK(s) failed",
    ] {
        assert!(
            reasons.iter().any(|r| r.contains(needle)),
            "no scenario reaches `{needle}`"
        );
    }
    let errors = want
        .as_object()
        .unwrap()
        .values()
        .filter(|g| g["outcome"].get("__error__").is_some())
        .count();
    assert!(errors >= 1, "no scenario makes Python raise");
    assert!(
        want.as_object()
            .unwrap()
            .values()
            .any(|g| g["outcome"][0] == json!(true)),
        "no scenario passes"
    );
}
