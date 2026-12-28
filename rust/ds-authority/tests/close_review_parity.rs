//! Parity between Python's close-time independent-review decisions and
//! `ds_authority::close_review`.
//!
//! One head-schema database and one `.planning` directory are seeded with work orders chosen
//! so that every way the stored verdict can be absent, unenveloped, stale, unreadable, failed,
//! unreviewable or passed is reached, in each store. Python's
//! `run_gate_check("independent_review")` with `run_checks=True` (git replaced by a scripted
//! answer, see `tools/review_reference.py`) and the port evaluate every one, and the verdict,
//! the reason and the questions put to git are compared. The stored-verdict waiver, its
//! warning and `refresh_stale_review` are compared over a table of inputs, the order of the
//! calls the refresh made included. The Python answers are frozen in
//! `tests/golden/close_review.json` (`rust/tools/regen-golden.sh` re-records them).

use std::cell::RefCell;
use std::collections::HashMap;
use std::path::Path;

use ds_authority::artifacts::set_wo_artifact;
use ds_authority::close_review::{
    independent_review_gate, refresh_stale_review, stored_unreviewable_warning,
    waive_stored_unreviewable_verdict, CommitProbe, Raised,
};
use ds_golden::{assert_same, golden, rust_bootstrap};
use rusqlite::{params, Connection};
use serde_json::{json, Map, Value};

const REFERENCE: &str = include_str!("../tools/review_reference.py");

const SHA: &str = "0123456789abcdef0123456789abcdef01234567";

/// A stored envelope around `content`.
fn envelope(generator: Value, sha: Value, content: &str) -> String {
    json!({
        "__ds_envelope__": 1,
        "generator": generator,
        "created_at": "2026-12-01T10:00:00+00:00",
        "head_commit_sha": sha,
        "content": content,
    })
    .to_string()
}

fn passed() -> String {
    json!({"passed": true, "summary": "all good"}).to_string()
}

fn failed() -> String {
    json!({
        "passed": false,
        "scores": {"quality_score": 0.62, "correctness_score": 0.79, "composite_score": 0.7},
        "completion": {"summary": "the work is complete"},
        "correctness": {"violations": [{"file": "a.py", "line": 3, "detail": "wrong branch"}]},
        "spawned_work_orders": [{"work_order_id": "gap-1", "title": "fix it"}],
    })
    .to_string()
}

struct Gate {
    id: &'static str,
    title: Option<&'static str>,
    /// "db", "disk" or "none".
    store: &'static str,
    text: String,
    probe: Value,
}

fn gate(
    id: &'static str,
    title: Option<&'static str>,
    store: &'static str,
    text: String,
    probe: Value,
) -> Gate {
    Gate {
        id,
        title,
        store,
        text,
        probe,
    }
}

fn gates() -> Vec<Gate> {
    let sha = || json!(SHA);
    let gen = || json!("ds work-order verify");
    vec![
        gate("none", Some("T"), "none", String::new(), Value::Null),
        gate("bare-db", Some("T"), "db", passed(), json!([])),
        gate("bare-disk", Some("T"), "disk", passed(), json!([])),
        gate(
            "no-generator",
            Some("T"),
            "db",
            envelope(json!(""), sha(), &passed()),
            json!([]),
        ),
        gate(
            "null-generator",
            Some("T"),
            "db",
            envelope(Value::Null, sha(), &passed()),
            json!([]),
        ),
        gate(
            "fresh-passed",
            Some("WO-X - a title"),
            "db",
            envelope(gen(), sha(), &passed()),
            json!([]),
        ),
        gate(
            "fresh-passed-probe-unknown",
            Some("T"),
            "db",
            envelope(gen(), sha(), &passed()),
            Value::Null,
        ),
        gate(
            "stale-one",
            Some("T"),
            "db",
            envelope(gen(), sha(), &passed()),
            json!(["fedcba9876543210fedcba9876543210fedcba98"]),
        ),
        gate(
            "stale-three",
            Some("T"),
            "db",
            envelope(gen(), sha(), &failed()),
            json!(["aaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbb", "cccc"]),
        ),
        gate(
            "stale-short-shas",
            Some("T"),
            "db",
            envelope(json!("g"), json!("abc"), &passed()),
            json!(["def"]),
        ),
        gate(
            "no-sha",
            Some("T"),
            "db",
            envelope(gen(), Value::Null, &passed()),
            json!(["would-be-stale"]),
        ),
        gate(
            "empty-sha",
            Some("T"),
            "db",
            envelope(gen(), json!(""), &passed()),
            json!(["would-be-stale"]),
        ),
        gate(
            "null-title",
            None,
            "db",
            envelope(gen(), sha(), &passed()),
            json!([]),
        ),
        gate(
            "stale-disk",
            Some("T"),
            "disk",
            envelope(gen(), sha(), &passed()),
            json!(["1111111111111111"]),
        ),
        gate(
            "fresh-disk",
            Some("T"),
            "disk",
            envelope(gen(), sha(), &passed()),
            json!([]),
        ),
        gate(
            "failed",
            Some("T"),
            "db",
            envelope(gen(), sha(), &failed()),
            json!([]),
        ),
        gate(
            "unreviewable-default-reason",
            Some("T"),
            "db",
            envelope(
                gen(),
                sha(),
                &json!({"passed": false, "unreviewable": true}).to_string(),
            ),
            json!([]),
        ),
        gate(
            "unreviewable-reason",
            Some("T"),
            "db",
            envelope(
                gen(),
                sha(),
                &json!({"passed": false, "unreviewable": true,
                        "unreviewable_reason": "graders hit a session limit"})
                .to_string(),
            ),
            json!([]),
        ),
        gate(
            "incomplete-record",
            Some("T"),
            "db",
            envelope(gen(), sha(), &json!({"passed": false}).to_string()),
            json!([]),
        ),
        gate(
            "not-json",
            Some("T"),
            "db",
            envelope(gen(), sha(), "{not json"),
            json!([]),
        ),
        gate(
            "json-list",
            Some("T"),
            "db",
            envelope(gen(), sha(), "[1, 2]"),
            json!([]),
        ),
        gate(
            "json-number",
            Some("T"),
            "db",
            envelope(gen(), sha(), "7"),
            json!([]),
        ),
        gate(
            "execution-note",
            Some("T"),
            "db",
            envelope(
                gen(),
                sha(),
                &json!({"passed": false, "summary": "no",
                        "test_execution": {"registered": 3, "executed": 1,
                                           "basis": "not_run_at_verify",
                                           "unexecuted": [{"reason": "timed out"}]}})
                .to_string(),
            ),
            json!([]),
        ),
        gate(
            "attested",
            Some("T"),
            "db",
            envelope(
                json!("ds work-order attest"),
                Value::Null,
                &json!({"passed": true, "certification_basis": "operator_attested"}).to_string(),
            ),
            Value::Null,
        ),
    ]
}

fn waivers() -> Value {
    let pre = "independent_review: unreviewable \u{2014}";
    json!([
        {"failures": [format!("{pre} no commit evidence found"), "tasks_done: 1 task(s)"],
         "ac": [], "escalated": false},
        {"failures": [format!("{pre} no commit evidence found")], "ac": ["executable_ac: x"],
         "escalated": false},
        {"failures": [format!("{pre} no commit evidence found")], "ac": [], "escalated": true},
        {"failures": ["independent_review: verdict is stale \u{2014} 1 work-order commit(s)"],
         "ac": [], "escalated": false},
        {"failures": ["independent_review: UNREVIEWABLE \u{2014} incomplete record"],
         "ac": [], "escalated": false},
        {"failures": ["independent_review: review failed \u{2014} no"], "ac": [], "escalated": false},
        {"failures": [], "ac": [], "escalated": false},
        {"failures": [format!("{pre} a"), format!("{pre} a"), format!("{pre} b"), "other"],
         "ac": [], "escalated": false},
        {"failures": [format!("{pre}    padded \u{3000} detail   ")], "ac": [], "escalated": false},
        {"failures": [format!("{pre} {}", "x".repeat(400))], "ac": [], "escalated": false},
        {"failures": [format!("{pre} {}\u{e9}", "y".repeat(299))], "ac": [], "escalated": false},
        {"failures": [pre.to_string()], "ac": [], "escalated": false},
        {"failures": ["independent_review: unreviewable \u{2014}no space"], "ac": [],
         "escalated": false},
        {"failures": ["Independent_review: unreviewable \u{2014} case"], "ac": [],
         "escalated": false},
    ])
}

fn refreshes() -> Value {
    let stale = "independent_review: verdict is stale \u{2014} 2 work-order commit(s) landed \
                 after it was produced (at abc; newest def). Re-run: ds work-order verify w";
    let unrevw = "independent_review: unreviewable \u{2014} no commit evidence found";
    let mut cases = Vec::new();
    let mut push = |ok: bool,
                    reason: Value,
                    force: bool,
                    after: Value,
                    verify: &str,
                    class: &str,
                    msg: &str| {
        cases.push(
            json!({"ok": ok, "reason": reason, "force": force, "gate_after": after,
                          "verify": verify, "class": class, "msg": msg}),
        );
    };
    // Stale, verify works, the fresh verdict passes / fails / is unreviewable.
    push(
        false,
        json!(stale),
        false,
        json!([true, null]),
        "ok",
        "",
        "",
    );
    push(
        false,
        json!(stale),
        false,
        json!([false, "independent_review: review failed \u{2014} x"]),
        "ok",
        "",
        "",
    );
    push(
        false,
        json!(stale),
        false,
        json!([false, unrevw]),
        "ok",
        "",
        "",
    );
    // Forced, already passing, not stale, no reason: nothing is re-verified.
    push(false, json!(stale), true, json!([true, null]), "ok", "", "");
    push(true, Value::Null, false, json!([true, null]), "ok", "", "");
    push(true, json!(stale), false, json!([true, null]), "ok", "", "");
    push(
        false,
        json!(unrevw),
        false,
        json!([true, null]),
        "ok",
        "",
        "",
    );
    push(
        false,
        json!("security_scan: the scan is stale"),
        false,
        json!([true, null]),
        "ok",
        "",
        "",
    );
    push(false, Value::Null, false, json!([true, null]), "ok", "", "");
    push(false, json!(""), false, json!([true, null]), "ok", "", "");
    // The refresh itself fails: the original failure stands and the error is recorded.
    push(
        false,
        json!(stale),
        false,
        json!([true, null]),
        "raise",
        "ValueError",
        "no provider",
    );
    push(
        false,
        json!(stale),
        false,
        json!([true, null]),
        "raise",
        "OSError",
        &"z".repeat(300),
    );
    push(
        false,
        json!(stale),
        false,
        json!([true, null]),
        "gate_raise",
        "",
        "",
    );
    Value::Array(cases)
}

fn scenario() -> Value {
    let gates: Vec<Value> = gates()
        .into_iter()
        .map(|g| {
            json!({"id": g.id, "title": g.title, "store": g.store, "text": g.text,
                   "probe": g.probe})
        })
        .collect();
    json!({"gates": gates, "waivers": waivers(), "refreshes": refreshes()})
}

fn seed(conn: &Connection, planning: &Path, scenario: &Value) {
    conn.pragma_update(None, "foreign_keys", "OFF").unwrap();
    for g in scenario["gates"].as_array().unwrap() {
        let id = g["id"].as_str().unwrap();
        conn.execute(
            "INSERT INTO business_work_orders (work_order_id, project_id, title, status, \
             created_at, work_order_type) VALUES (?, 'p', ?, 'pushed', '2026-12-01T00:00:00+00:00', \
             'infrastructure')",
            params![id, g["title"].as_str()],
        )
        .unwrap();
        let text = g["text"].as_str().unwrap();
        match g["store"].as_str().unwrap() {
            "db" => {
                assert!(set_wo_artifact(conn, id, "review_verdict", text, "", "t", None).unwrap());
            }
            "disk" => {
                let dir = planning.join("work-orders").join(id);
                std::fs::create_dir_all(&dir).unwrap();
                std::fs::write(dir.join("review-verdict.json"), text).unwrap();
            }
            _ => {}
        }
    }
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

fn error_class_folded(v: &mut Value) {
    if let Some(o) = v.as_object_mut() {
        if o.contains_key("__error__") {
            o.insert("__error__".into(), json!("error"));
        }
    }
}

fn port_gates(conn: &Connection, planning: &Path, scenario: &Value) -> Value {
    let mut answers = HashMap::new();
    for g in scenario["gates"].as_array().unwrap() {
        let list = g["probe"].as_array().map(|a| {
            a.iter()
                .map(|s| s.as_str().unwrap().to_string())
                .collect::<Vec<_>>()
        });
        answers.insert(g["id"].as_str().unwrap().to_string(), list);
    }
    let probe = Scripted {
        answers,
        calls: RefCell::new(Vec::new()),
    };
    let mut out = Map::new();
    for g in scenario["gates"].as_array().unwrap() {
        let id = g["id"].as_str().unwrap();
        probe.calls.borrow_mut().clear();
        let outcome = match independent_review_gate(conn, id, Some(planning), &probe) {
            Ok((ok, reason)) => json!([ok, reason]),
            Err(_) => json!({"__error__": "error"}),
        };
        out.insert(
            id.to_string(),
            json!({"outcome": outcome, "probe_calls": probe.calls.borrow().clone()}),
        );
    }
    Value::Object(out)
}

fn port_waivers(scenario: &Value) -> Value {
    let strings = |v: &Value| -> Vec<String> {
        v.as_array()
            .unwrap()
            .iter()
            .map(|s| s.as_str().unwrap().to_string())
            .collect()
    };
    Value::Array(
        scenario["waivers"]
            .as_array()
            .unwrap()
            .iter()
            .map(|w| {
                let (remaining, waived) = waive_stored_unreviewable_verdict(
                    &strings(&w["failures"]),
                    &strings(&w["ac"]),
                    w["escalated"].as_bool().unwrap(),
                );
                let warning = stored_unreviewable_warning(&waived);
                json!({"remaining": remaining, "waived": waived, "warning": warning})
            })
            .collect(),
    )
}

fn port_refreshes(scenario: &Value) -> Value {
    Value::Array(
        scenario["refreshes"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| {
                let log = RefCell::new(Vec::<&str>::new());
                let mut meta = Map::new();
                let verify_mode = r["verify"].as_str().unwrap().to_string();
                let after = r["gate_after"].clone();
                let class = r["class"].as_str().unwrap().to_string();
                let msg = r["msg"].as_str().unwrap().to_string();
                let (ok, reason) = refresh_stale_review(
                    r["ok"].as_bool().unwrap(),
                    r["reason"].as_str().map(str::to_string),
                    r["force"].as_bool().unwrap(),
                    &mut || {
                        log.borrow_mut().push("gate");
                        if verify_mode == "gate_raise" {
                            return Err(Raised {
                                class: "RuntimeError".into(),
                                message: "gate read failed".into(),
                            });
                        }
                        Ok((
                            after[0].as_bool().unwrap(),
                            after[1].as_str().map(str::to_string),
                        ))
                    },
                    &mut || {
                        log.borrow_mut().push("verify");
                        if r["verify"] == "raise" {
                            return Err(Raised {
                                class: class.clone(),
                                message: msg.clone(),
                            });
                        }
                        Ok(())
                    },
                    &mut meta,
                );
                json!({"ok": ok, "reason": reason, "log": log.borrow().clone(), "meta": meta})
            })
            .collect(),
    )
}

#[test]
fn the_close_time_review_decisions_match_python() {
    let inputs = scenario();
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("studio.db");
    let planning = dir.path().join("planning");
    rust_bootstrap(&db);
    let conn = Connection::open(&db).unwrap();
    seed(&conn, &planning, &inputs);
    let scenario_file = dir.path().join("scenario.json");
    std::fs::write(&scenario_file, serde_json::to_vec(&inputs).unwrap()).unwrap();

    let mut want = golden(env!("CARGO_MANIFEST_DIR"), "close_review", &inputs, |py| {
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
    for (_, g) in want["gates"].as_object_mut().unwrap() {
        error_class_folded(&mut g["outcome"]);
    }

    let got = json!({
        "gates": port_gates(&conn, &planning, &inputs),
        "waivers": port_waivers(&inputs),
        "refreshes": port_refreshes(&inputs),
    });
    for section in ["gates", "waivers", "refreshes"] {
        assert_same(&got[section], &want[section], section);
        assert_eq!(
            serde_json::to_string(&got[section]).unwrap(),
            serde_json::to_string(&want[section]).unwrap(),
            "{section}: key order or number spelling differs"
        );
    }

    // The scenario has to reach each branch, or an unreached one could be lost.
    let reasons: Vec<String> = want["gates"]
        .as_object()
        .unwrap()
        .values()
        .filter_map(|g| g["outcome"][1].as_str().map(str::to_string))
        .collect();
    for needle in [
        "not found. Run: ds work-order verify",
        "lacks a provenance envelope",
        "verdict is stale",
        "is not valid JSON",
        "unreviewable",
        "UNREVIEWABLE",
        "review failed",
        "CHECKS NOT EXECUTED",
    ] {
        assert!(
            reasons.iter().any(|r| r.contains(needle)),
            "no scenario reaches `{needle}`"
        );
    }
    let errors = want["gates"]
        .as_object()
        .unwrap()
        .values()
        .filter(|g| g["outcome"].get("__error__").is_some())
        .count();
    assert!(errors >= 2, "no scenario makes Python raise");
    assert!(
        want["gates"]
            .as_object()
            .unwrap()
            .values()
            .any(|g| g["outcome"][0] == json!(true)),
        "no scenario passes"
    );
    assert!(
        want["refreshes"]
            .as_array()
            .unwrap()
            .iter()
            .any(|r| r["meta"].get("independent_review_refresh_error").is_some())
            && want["refreshes"]
                .as_array()
                .unwrap()
                .iter()
                .any(|r| r["meta"].get("independent_review_refreshed").is_some()),
        "the refresh scenarios reach neither the success nor the error branch"
    );
}
