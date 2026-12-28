//! Parity between the Python close advisories and `ds_authority::close_advisories`.
//!
//! One head-schema database and one `.planning` directory are seeded with a few dozen work
//! orders chosen so that every verdict state, every ledger shape, both stores of each, every
//! way the two copies of a ledger can be ordered, and every criteria mix is reached. Python's
//! `verdict_state`, the three advisory wrappers, `read_unverified_ledger`,
//! `unverified_risk_fields`, `_ledger_verdict_mismatch` and the criteria report (see
//! `tools/advisories_reference.py`) answer for each, and the port's answers are compared with
//! them as whole documents, key order included. The Python answers are frozen in
//! `tests/golden/close_advisories.json` (`rust/tools/regen-golden.sh` re-records them).
//!
//! The seed is built from a JSON scenario, so the fixture's input digest changes when the
//! scenario does. File times are set explicitly, so the newest-copy rule does not depend on
//! when the test runs.

use std::path::Path;
use std::time::{Duration, SystemTime};

use ds_authority::artifacts::set_wo_artifact;
use ds_authority::close_advisories as adv;
use ds_golden::{assert_same, golden, rust_bootstrap};
use rusqlite::{params, Connection};
use serde_json::{json, Map, Value};

const REFERENCE: &str = include_str!("../tools/advisories_reference.py");

/// An authority-side artifact: an envelope around `content`, or the text as stored.
fn env(content: &str, created_at: Value) -> Value {
    json!({"form": "env", "content": content, "created_at": created_at})
}

fn bare(content: &str) -> Value {
    json!({"form": "bare", "content": content})
}

fn disk(content: Value, mtime: i64) -> Value {
    json!({"file": content, "mtime": mtime})
}

fn wo(id: &str) -> Map<String, Value> {
    let mut m = Map::new();
    m.insert("id".into(), json!(id));
    m
}

fn with(id: &str, key: &str, v: Value) -> Map<String, Value> {
    let mut m = wo(id);
    m.insert(key.into(), v);
    m
}

const T0: &str = "2026-03-01T00:00:00+00:00";

fn verdict(v: Value) -> String {
    v.to_string()
}

fn scenario() -> Value {
    let mut w: Vec<Map<String, Value>> = Vec::new();
    let mut v = |id: &str, a: Value| w.push(with(id, "verdict", a));

    // ---- verdict states
    v(
        "v-passed",
        env(
            &verdict(json!({"passed": true, "summary": "all good",
                "test_execution": {"basis": "executed", "registered": 3, "executed": 3}})),
            json!(T0),
        ),
    );
    v(
        "v-passed-none-registered",
        env(
            &verdict(json!({"passed": true,
                "test_execution": {"basis": "none_registered", "registered": 0}})),
            json!(T0),
        ),
    );
    v(
        "v-passed-not-run",
        env(
            &verdict(json!({"passed": true, "summary": "s",
                "test_execution": {"basis": "not_run_at_verify", "registered": 4}})),
            json!(T0),
        ),
    );
    v(
        "v-passed-not-run-no-count",
        env(
            &verdict(json!({"passed": true, "test_execution": {"basis": "not_run_at_verify"}})),
            json!(T0),
        ),
    );
    v(
        "v-passed-not-run-odd-count",
        env(
            &verdict(json!({"passed": true,
                "test_execution": {"basis": "not_run_at_verify", "registered": 1.5}})),
            json!(T0),
        ),
    );
    v(
        "v-passed-not-run-text-count",
        env(
            &verdict(json!({"passed": true,
                "test_execution": {"basis": "not_run_at_verify", "registered": "two", "extra": [1, {"a": null}]}})),
            json!(T0),
        ),
    );
    v(
        "v-passed-execution-list",
        env(
            &verdict(json!({"passed": true, "test_execution": ["not", "a", "dict"]})),
            json!(T0),
        ),
    );
    v(
        "v-passed-other-basis",
        env(
            &verdict(json!({"passed": true, "test_execution": {"basis": "something_else"}})),
            json!(T0),
        ),
    );
    v(
        "v-attachment-text",
        env(
            &verdict(json!({"passed": true, "attachment_pressure": "split this work order"})),
            json!(T0),
        ),
    );
    v(
        "v-attachment-dict",
        env(
            &verdict(json!({"passed": true,
                "attachment_pressure": {"rounds": 3, "bound": 2.5, "why": "caf\u{e9}"}})),
            json!(T0),
        ),
    );
    v(
        "v-attachment-falsy",
        env(
            &verdict(json!({"passed": true, "attachment_pressure": "", "test_execution": {}})),
            json!(T0),
        ),
    );
    v(
        "v-failed-summary",
        env(
            &verdict(json!({"passed": false, "summary": "  two gaps found  "})),
            json!(T0),
        ),
    );
    v(
        "v-failed-findings-only",
        env(
            &verdict(json!({"passed": false,
                "gaps": [{"title": "a gap"}, "plain", 3, null],
                "failure_reasons": ["first"]})),
            json!(T0),
        ),
    );
    v(
        "v-failed-role-summary",
        env(
            &verdict(json!({"passed": false,
                "scores": {"completion_score": 1.0, "quality_score": 0.5},
                "completion": {"summary": "completion is fine"},
                "quality": {"summary": "quality is not", "violations": [{"detail": "bad"}]}})),
            json!(T0),
        ),
    );
    v(
        "v-failed-violations",
        env(
            &verdict(json!({"passed": false,
                "correctness": {"violations": [{"rule": "r1", "file": "a.py", "line": 3}]}})),
            json!(T0),
        ),
    );
    v(
        "v-failed-long",
        env(
            &verdict(
                json!({"passed": false, "gaps": [{"detail": "x".repeat(200)},
                {"detail": "y".repeat(200)}]}),
            ),
            json!(T0),
        ),
    );
    v(
        "v-failed-spawned",
        env(
            &verdict(json!({"passed": false, "summary": "s",
                "spawned_work_orders": [{"work_order_id": "g1", "title": "t"}]})),
            json!(T0),
        ),
    );
    v(
        "v-passed-truthy-string",
        env(
            &verdict(json!({"passed": "yes", "summary": "x"})),
            json!(T0),
        ),
    );
    v(
        "v-passed-one",
        env(&verdict(json!({"passed": 1, "gaps": ["g"]})), json!(T0)),
    );
    v(
        "v-empty-record",
        env(&verdict(json!({"passed": false})), json!(T0)),
    );
    v(
        "v-empty-record-empty-lists",
        env(
            &verdict(json!({"passed": false, "gaps": [], "completion": {"summary": "  "}})),
            json!(T0),
        ),
    );
    v(
        "v-unreviewable-key",
        env(
            &verdict(
                json!({"unreviewable": true, "passed": false, "summary": "grader outage",
                "test_execution": {"basis": "none_registered"}}),
            ),
            json!(T0),
        ),
    );
    v(
        "v-unreviewable-no-summary",
        env(&verdict(json!({"unreviewable": 1})), json!(T0)),
    );
    v(
        "v-unreviewable-prefix",
        env(
            &verdict(json!({"passed": false,
                "summary": "Independent Review UNREVIEWABLE: no commits"})),
            json!(T0),
        ),
    );
    v(
        "v-prefix-not-at-start",
        env(
            &verdict(json!({"passed": false,
                "summary": "it says independent review unreviewable in the middle"})),
            json!(T0),
        ),
    );
    v(
        "v-summary-not-text",
        env(&verdict(json!({"passed": false, "summary": 5})), json!(T0)),
    );
    v(
        "v-role-summary-not-text",
        env(
            &verdict(json!({"passed": false, "completion": {"summary": 7}})),
            json!(T0),
        ),
    );
    v("v-no-envelope", bare(&verdict(json!({"passed": true}))));
    v(
        "v-envelope-empty-generator",
        json!({"form": "env", "content": verdict(json!({"passed": true})),
               "created_at": T0, "generator": ""}),
    );
    v(
        "v-envelope-number-generator",
        json!({"form": "env", "content": verdict(json!({"passed": true})),
               "created_at": T0, "generator": 5}),
    );
    v(
        "v-envelope-object-generator",
        json!({"form": "env", "content": verdict(json!({"passed": true})),
               "created_at": T0, "generator": {"name": "g", "n": [1, 2.5]}}),
    );
    v("v-not-json", env("not json{", json!(T0)));
    v("v-empty-content", env("", json!(T0)));
    v("v-bad-json-position", env("{\"a\": }", json!(T0)));
    v(
        "v-long-bad-json",
        env(&format!("[{}", "1, ".repeat(80)), json!(T0)),
    );
    v("v-not-object", env("[1, 2]", json!(T0)));
    v("v-scalar", env("7", json!(T0)));
    v("v-null-json", env("null", json!(T0)));
    // The verdict on disk only, and on both stores.
    w.push(with(
        "v-disk-enveloped",
        "verdict_disk",
        disk(
            env(
                &verdict(json!({"passed": false, "summary": "from disk"})),
                json!(T0),
            ),
            1_700_000_000,
        ),
    ));
    w.push(with(
        "v-disk-bare",
        "verdict_disk",
        disk(bare(&verdict(json!({"passed": true}))), 1_700_000_000),
    ));
    let mut both = with(
        "v-both-stores",
        "verdict",
        env(
            &verdict(json!({"passed": true, "summary": "authority"})),
            json!(T0),
        ),
    );
    both.insert(
        "verdict_disk".into(),
        disk(
            env(
                &verdict(json!({"passed": false, "summary": "disk"})),
                json!(T0),
            ),
            1_700_000_000,
        ),
    );
    w.push(both);
    w.push(wo("v-nothing"));

    // ---- the residual-risk ledger
    let ledger = |unverified: Value, extra: Value| -> String {
        let mut m = json!({"work_order_id": "w", "unverified": unverified});
        for (k, val) in extra.as_object().unwrap() {
            m[k] = val.clone();
        }
        m.to_string()
    };
    let two = json!(["no way to test the timeout", {"risk": "clock skew", "detail": "caf\u{e9}"}]);
    let mut l = |id: &str, a: Value| w.push(with(id, "ledger", a));
    l(
        "l-empty",
        env(&ledger(json!([]), json!({"count": 0})), json!(T0)),
    );
    l(
        "l-items",
        env(&ledger(two.clone(), json!({"count": 2})), json!(T0)),
    );
    l(
        "l-truncated",
        env(&ledger(two.clone(), json!({"truncated": true})), json!(T0)),
    );
    l(
        "l-truncated-falsy",
        env(&ledger(two.clone(), json!({"truncated": 0})), json!(T0)),
    );
    l("l-bare", bare(&ledger(json!(["one"]), json!({}))));
    l(
        "l-unverified-string",
        env(&ledger(json!("abc"), json!({})), json!(T0)),
    );
    l(
        "l-unverified-string-unicode",
        env(&ledger(json!("caf\u{e9}\u{1f600}"), json!({})), json!(T0)),
    );
    l(
        "l-unverified-dict",
        env(&ledger(json!({"a": 1, "b": 2}), json!({})), json!(T0)),
    );
    l(
        "l-unverified-int",
        env(&ledger(json!(5), json!({})), json!(T0)),
    );
    l(
        "l-unverified-float",
        env(&ledger(json!(2.5), json!({})), json!(T0)),
    );
    l(
        "l-unverified-true",
        env(&ledger(json!(true), json!({})), json!(T0)),
    );
    l(
        "l-unverified-zero",
        env(&ledger(json!(0), json!({})), json!(T0)),
    );
    l(
        "l-unverified-missing",
        env(&json!({"count": 1}).to_string(), json!(T0)),
    );
    l("l-not-json", env("{bad", json!(T0)));
    l("l-not-json-empty", env("", json!(T0)));
    l("l-not-object", env("[1]", json!(T0)));
    l("l-null", env("null", json!(T0)));
    // The ledger beside a verdict: same run, a different run, no stamp, every shape the
    // verdict's own timestamp can take.
    let stamped = |at: &str| ledger(two.clone(), json!({"verified_at": at}));
    let mut paired = |id: &str, led: Value, ver: Option<Value>, ver_disk: Option<Value>| {
        let mut m = with(id, "ledger", led);
        if let Some(a) = ver {
            m.insert("verdict".into(), a);
        }
        if let Some(a) = ver_disk {
            m.insert("verdict_disk".into(), a);
        }
        w.push(m);
    };
    let at = "2026-05-01T10:00:00+00:00";
    let at2 = "2026-05-01T10:00:09+00:00";
    paired(
        "p-match-completed",
        env(&stamped(at), json!(T0)),
        Some(env(
            &verdict(json!({"passed": true, "completed_at": at})),
            json!(T0),
        )),
        None,
    );
    paired(
        "p-mismatch-completed",
        env(&stamped(at), json!(T0)),
        Some(env(
            &verdict(json!({"passed": true, "completed_at": at2})),
            json!(T0),
        )),
        None,
    );
    paired(
        "p-mismatch-verified",
        env(&stamped(at), json!(T0)),
        Some(env(
            &verdict(json!({"passed": true, "verified_at": at2})),
            json!(T0),
        )),
        None,
    );
    paired(
        "p-completed-wins-over-verified",
        env(&stamped(at), json!(T0)),
        Some(env(
            &verdict(json!({"completed_at": at, "verified_at": at2, "passed": true})),
            json!(T0),
        )),
        None,
    );
    paired(
        "p-empty-completed-falls-to-verified",
        env(&stamped(at), json!(T0)),
        Some(env(
            &verdict(json!({"completed_at": "", "verified_at": at2, "passed": true})),
            json!(T0),
        )),
        None,
    );
    paired(
        "p-verdict-stamp-not-text",
        env(&stamped(at), json!(T0)),
        Some(env(
            &verdict(json!({"completed_at": 12345, "passed": true})),
            json!(T0),
        )),
        None,
    );
    paired(
        "p-verdict-no-stamp",
        env(&stamped(at), json!(T0)),
        Some(env(&verdict(json!({"passed": true})), json!(T0))),
        None,
    );
    paired(
        "p-ledger-no-stamp",
        env(&ledger(two.clone(), json!({})), json!(T0)),
        Some(env(&verdict(json!({"completed_at": at2})), json!(T0))),
        None,
    );
    paired(
        "p-ledger-stamp-not-text",
        env(&ledger(two.clone(), json!({"verified_at": 5})), json!(T0)),
        Some(env(&verdict(json!({"completed_at": at2})), json!(T0))),
        None,
    );
    paired(
        "p-ledger-stamp-empty",
        env(&ledger(two.clone(), json!({"verified_at": ""})), json!(T0)),
        Some(env(&verdict(json!({"completed_at": at2})), json!(T0))),
        None,
    );
    paired("p-no-verdict", env(&stamped(at), json!(T0)), None, None);
    paired(
        "p-verdict-not-json",
        env(&stamped(at), json!(T0)),
        Some(env("{bad", json!(T0))),
        None,
    );
    paired(
        "p-verdict-not-object",
        env(&stamped(at), json!(T0)),
        Some(env("[1]", json!(T0))),
        None,
    );
    paired(
        "p-verdict-empty",
        env(&stamped(at), json!(T0)),
        Some(env("", json!(T0))),
        None,
    );
    // The verdict on disk is the whole file: an envelope whose `content` is the verdict.
    paired(
        "p-disk-verdict-enveloped-mismatch",
        env(&stamped(at), json!(T0)),
        None,
        Some(disk(
            env(
                &verdict(json!({"completed_at": at2, "passed": true})),
                json!(T0),
            ),
            1_700_000_000,
        )),
    );
    paired(
        "p-disk-verdict-enveloped-match",
        env(&stamped(at), json!(T0)),
        None,
        Some(disk(
            env(
                &verdict(json!({"completed_at": at, "passed": true})),
                json!(T0),
            ),
            1_700_000_000,
        )),
    );
    paired(
        "p-disk-verdict-bare-mismatch",
        env(&stamped(at), json!(T0)),
        None,
        Some(disk(
            bare(&verdict(json!({"verified_at": at2}))),
            1_700_000_000,
        )),
    );
    paired(
        "p-disk-verdict-bad-content",
        env(&stamped(at), json!(T0)),
        None,
        Some(disk(env("{not json", json!(T0)), 1_700_000_000)),
    );
    paired(
        "p-disk-verdict-non-utf8",
        env(&stamped(at), json!(T0)),
        None,
        Some(json!({"bytes": "ff fe 7b", "mtime": 1_700_000_000})),
    );
    paired(
        "p-authority-verdict-wins-over-disk",
        env(&stamped(at), json!(T0)),
        Some(env(&verdict(json!({"completed_at": at})), json!(T0))),
        Some(disk(
            env(&verdict(json!({"completed_at": at2})), json!(T0)),
            1_700_000_000,
        )),
    );

    // ---- the ledger on disk, and the newer of two copies
    let ld = |text: &str, mtime: i64| json!({"file": bare(text), "mtime": mtime});
    let mut d = |id: &str, auth: Option<Value>, file: Value| {
        let mut m = wo(id);
        if let Some(a) = auth {
            m.insert("ledger".into(), a);
        }
        m.insert("ledger_disk".into(), file);
        w.push(m);
    };
    d(
        "d-only",
        None,
        ld(&ledger(json!(["from disk"]), json!({})), 1_700_000_000),
    );
    d("d-only-not-json", None, ld("{bad", 1_700_000_000));
    d("d-only-empty", None, ld("", 1_700_000_000));
    d("d-only-not-object", None, ld("[1, 2]", 1_700_000_000));
    d(
        "d-only-crlf",
        None,
        ld(
            "{\"unverified\": [\"a\"],\r\n \"truncated\": true}",
            1_700_000_000,
        ),
    );
    d(
        "d-only-crlf-bad-json",
        None,
        ld("{\r\n\"a\": }\rx", 1_700_000_000),
    );
    d("d-only-cr-bad-json", None, ld("[1,\r2,\r,", 1_700_000_000));
    d(
        "d-only-enveloped-text",
        None,
        disk(
            env(&ledger(json!(["inner"]), json!({})), json!(T0)),
            1_700_000_000,
        ),
    );
    d(
        "d-non-utf8-start",
        None,
        json!({"bytes": "7b 22 61 22 ff", "mtime": 1_700_000_000}),
    );
    d(
        "d-non-utf8-continuation",
        None,
        json!({"bytes": "e2 82 61", "mtime": 1_700_000_000}),
    );
    d(
        "d-non-utf8-truncated",
        None,
        json!({"bytes": "7b 20 e2 82", "mtime": 1_700_000_000}),
    );
    let auth = |created: Value| env(&ledger(json!(["authority"]), json!({})), created);
    let disk_newer = ld(&ledger(json!(["disk"]), json!({})), 1_790_000_000); // 2026-09
    let disk_older = ld(&ledger(json!(["disk"]), json!({})), 1_700_000_000); // 2023-11
    d(
        "d-newer-than-authority",
        Some(auth(json!(T0))),
        disk_newer.clone(),
    );
    d(
        "d-older-than-authority",
        Some(auth(json!(T0))),
        disk_older.clone(),
    );
    d(
        "d-authority-no-created-at",
        Some(auth(Value::Null)),
        disk_older.clone(),
    );
    d(
        "d-authority-empty-created-at",
        Some(auth(json!(""))),
        disk_older.clone(),
    );
    d(
        "d-authority-garbage-created-at",
        Some(auth(json!("garbage"))),
        disk_older.clone(),
    );
    d(
        "d-authority-number-created-at",
        Some(auth(json!(5))),
        disk_older.clone(),
    );
    d(
        "d-authority-naive-created-at",
        Some(auth(json!("2026-03-01T00:00:00"))),
        disk_newer.clone(),
    );
    d(
        "d-authority-date-created-at",
        Some(auth(json!("2026-03-01"))),
        disk_newer.clone(),
    );
    d(
        "d-authority-z-created-at",
        Some(auth(json!("2026-03-01T00:00:00Z"))),
        disk_newer.clone(),
    );
    d(
        "d-authority-offset-ahead",
        // The same wall clock as the disk copy's time (2026-09-21T14:13:20Z), an hour east:
        // an hour EARLIER in UTC, so the disk copy is newer. Ignoring the offset reads a tie.
        Some(auth(json!("2026-09-21T14:13:20+01:00"))),
        ld(&ledger(json!(["disk"]), json!({})), 1_790_000_000),
    );
    d(
        "d-authority-offset-behind",
        // 14:43:20 UTC, half an hour after the disk copy; ignoring the offset reads 13:43:20.
        Some(auth(json!("2026-09-21T13:43:20-01:00"))),
        ld(&ledger(json!(["disk"]), json!({})), 1_790_000_000),
    );
    d(
        "d-authority-fraction",
        Some(auth(json!("2026-09-21T14:13:20.000001+00:00"))),
        ld(&ledger(json!(["disk"]), json!({})), 1_790_000_000),
    );
    d(
        "d-authority-equal-time",
        Some(auth(json!("2026-09-21T14:13:20+00:00"))),
        ld(&ledger(json!(["disk"]), json!({})), 1_790_000_000),
    );
    d(
        "d-authority-space-separator",
        Some(auth(json!("2026-03-01 00:00:00+00:00"))),
        disk_newer.clone(),
    );
    d(
        "d-authority-bare-text",
        Some(bare(&ledger(json!(["authority"]), json!({})))),
        disk_older.clone(),
    );
    d(
        "d-newer-disk-unreadable",
        Some(auth(json!(T0))),
        ld("{bad", 1_790_000_000),
    );
    d(
        "d-newer-disk-non-utf8",
        Some(auth(json!(T0))),
        json!({"bytes": "ff", "mtime": 1_790_000_000}),
    );
    d(
        "d-older-disk-non-utf8-is-never-read",
        Some(auth(json!(T0))),
        json!({"bytes": "ff", "mtime": 1_700_000_000}),
    );

    // ---- the criteria report
    let tasks = |id: &str, rows: Vec<(&str, Option<&str>)>| {
        let mut m = wo(id);
        m.insert(
            "tasks".into(),
            Value::Array(rows.into_iter().map(|(t, a)| json!([t, a])).collect()),
        );
        m
    };
    w.push(tasks("c-none", vec![]));
    w.push(tasks(
        "c-all-executable",
        vec![
            ("a", Some("TEST-CHECK: tests/a.py")),
            ("b", Some("SQL-CHECK: SELECT 1")),
        ],
    ));
    w.push(tasks(
        "c-mixed",
        vec![
            ("t executable", Some("prose first\nTEST-CHECK: tests/a.py")),
            ("t prose", Some("it should look right")),
            ("t empty", Some("")),
            ("t null", None),
            ("t lowercase", Some("  test-check: x")),
            ("t unknown kind", Some("FOO-CHECK: nothing evaluates this")),
            ("t malformed", Some("TESTCHECK: nope")),
            ("", Some("no title")),
            ("caf\u{e9} \u{1f600}", Some("prose")),
            ("0", Some("prose")),
            ("t carriage", Some("a\rSQL-CHECK: SELECT 1")),
            ("t line sep", Some("a\u{2028}TEST-CHECK: x")),
        ],
    ));
    w.push(tasks(
        "c-all-prose",
        vec![("a", Some("prose")), ("b", None)],
    ));
    for (id, total, executable) in [
        ("c-third", 3, 1),
        ("c-two-thirds", 3, 2),
        ("c-1-16", 16, 1),
        ("c-3-16", 16, 3),
        ("c-5-16", 16, 5),
        ("c-7-16", 16, 7),
        ("c-1-8", 8, 1),
        ("c-1-80", 80, 1),
        ("c-1-7", 7, 1),
        ("c-6-7", 7, 6),
    ] {
        let rows: Vec<(String, Option<String>)> = (0..total)
            .map(|i| {
                (
                    format!("task {i}"),
                    Some(if i < executable {
                        "TEST-CHECK: tests/a.py".to_string()
                    } else {
                        "prose".to_string()
                    }),
                )
            })
            .collect();
        let mut m = wo(id);
        m.insert(
            "tasks".into(),
            Value::Array(rows.into_iter().map(|(t, a)| json!([t, a])).collect()),
        );
        w.push(m);
    }
    // The same title twice, and a work order with no artifacts at all.
    w.push(tasks(
        "c-duplicate-titles",
        vec![("same", Some("prose")), ("same", Some("TEST-CHECK: x"))],
    ));

    json!({"work_orders": w})
}

fn write_file(root: &Path, id: &str, name: &str, spec: &Value) {
    let dir = root.join("work-orders").join(id);
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(name);
    let bytes: Vec<u8> = if let Some(hex) = spec.get("bytes").and_then(Value::as_str) {
        hex.split(' ')
            .map(|h| u8::from_str_radix(h, 16).unwrap())
            .collect()
    } else {
        stored_text(&spec["file"]).into_bytes()
    };
    std::fs::write(&path, bytes).unwrap();
    let file = std::fs::OpenOptions::new().write(true).open(&path).unwrap();
    let when = SystemTime::UNIX_EPOCH + Duration::from_secs(spec["mtime"].as_i64().unwrap() as u64);
    file.set_modified(when).unwrap();
}

/// The text an artifact spec stores: an envelope around the content, or the content itself.
fn stored_text(spec: &Value) -> String {
    let content = spec["content"].as_str().unwrap().to_string();
    if spec["form"] != "env" {
        return content;
    }
    let mut obj = Map::new();
    obj.insert("__ds_envelope__".into(), json!(1));
    obj.insert(
        "generator".into(),
        spec.get("generator")
            .cloned()
            .unwrap_or(json!("ds work-order verify")),
    );
    if !spec["created_at"].is_null() {
        obj.insert("created_at".into(), spec["created_at"].clone());
    }
    obj.insert("head_commit_sha".into(), Value::Null);
    obj.insert("content".into(), json!(content));
    Value::Object(obj).to_string()
}

fn seed(conn: &Connection, planning: &Path, scenario: &Value) -> Vec<String> {
    conn.pragma_update(None, "foreign_keys", "OFF").unwrap();
    let mut ids = Vec::new();
    for entry in scenario["work_orders"].as_array().unwrap() {
        let id = entry["id"].as_str().unwrap();
        ids.push(id.to_string());
        for (field, kind, key) in [
            ("verdict", "review_verdict", ""),
            ("ledger", "report", "unverified_risks"),
        ] {
            if let Some(spec) = entry.get(field) {
                assert!(
                    set_wo_artifact(conn, id, kind, &stored_text(spec), key, T0, None).unwrap()
                );
            }
        }
        if let Some(spec) = entry.get("verdict_disk") {
            write_file(planning, id, "review-verdict.json", spec);
        }
        if let Some(spec) = entry.get("ledger_disk") {
            write_file(planning, id, "unverified-risks.json", spec);
        }
        for (n, t) in entry
            .get("tasks")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .enumerate()
        {
            let stamp = format!("2026-01-01T00:00:{n:02}Z");
            conn.execute(
                "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, \
                 description, status, created_at, updated_at, acceptance_criteria) \
                 VALUES (?, ?, 'p', ?, 'd', 'pending', ?, ?, ?)",
                params![
                    format!("{id}-t{n}"),
                    id,
                    t[0].as_str(),
                    stamp,
                    stamp,
                    t[1].as_str()
                ],
            )
            .unwrap();
        }
    }
    ids
}

/// Python's answer, with its exception classes folded to one word: the port's refusals are
/// not Python's classes.
fn normalise(v: &mut Value) {
    match v {
        Value::Object(m) if m.len() == 1 && m.contains_key("__error__") => {
            *v = json!({"__error__": "error"});
        }
        Value::Object(m) => m.values_mut().for_each(normalise),
        Value::Array(a) => a.iter_mut().for_each(normalise),
        _ => {}
    }
}

fn fail(e: impl std::fmt::Display) -> Value {
    let _ = e.to_string();
    json!({"__error__": "error"})
}

fn pairs(fields: Vec<(String, Value)>) -> Value {
    Value::Object(fields.into_iter().collect())
}

fn port_answer(conn: &Connection, planning: &Path, id: &str) -> Value {
    let root = Some(planning);
    let state = adv::verdict_state(conn, id, root);
    let ledger = adv::read_unverified_ledger(conn, id, root);
    let report = ds_authority::close_gates::read_wo_tasks(conn, id)
        .and_then(|t| adv::acceptance_criteria_determinism(&t));
    let mut out = Map::new();
    out.insert(
        "verdict_state".into(),
        match &state {
            Ok(s) => s.doc.clone(),
            Err(e) => fail(e),
        },
    );
    out.insert(
        "caveat_not_run_here".into(),
        json!(adv::work_order_execution_caveat(conn, id, root, false)),
    );
    out.insert(
        "caveat_ran_here".into(),
        json!(adv::work_order_execution_caveat(conn, id, root, true)),
    );
    out.insert(
        "attachment_pressure".into(),
        json!(adv::work_order_attachment_pressure(conn, id, root)),
    );
    out.insert(
        "ledger".into(),
        match &ledger {
            Ok(Some(l)) => adv::to_value(l).unwrap(),
            Ok(None) => Value::Null,
            Err(e) => fail(&e.message),
        },
    );
    out.insert(
        "risk_fields".into(),
        pairs(adv::unverified_risk_fields(conn, id, root)),
    );
    out.insert(
        "criteria_report".into(),
        match &report {
            Ok(r) => r.clone(),
            Err(e) => fail(e),
        },
    );
    if let Ok(Some(l)) = &ledger {
        out.insert(
            "ledger_mismatch".into(),
            json!(adv::ledger_verdict_mismatch(l, conn, id, root)),
        );
    }
    if let Ok(r) = &report {
        out.insert(
            "criteria_fields".into(),
            pairs(adv::criteria_result_fields(r)),
        );
    }
    Value::Object(out)
}

#[test]
fn close_advisories_match_python() {
    let inputs = scenario();
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("authority.db");
    rust_bootstrap(&db);
    let planning = dir.path().join("planning");
    let conn = Connection::open(&db).unwrap();
    let ids = seed(&conn, &planning, &inputs);
    let ids_file = dir.path().join("ids.json");
    std::fs::write(&ids_file, serde_json::to_vec(&ids).unwrap()).unwrap();

    let mut want = golden(
        env!("CARGO_MANIFEST_DIR"),
        "close_advisories",
        &inputs,
        |py| {
            serde_json::from_str(&py.run(
                REFERENCE,
                &[
                    db.to_str().unwrap(),
                    planning.to_str().unwrap(),
                    ids_file.to_str().unwrap(),
                ],
            ))
            .unwrap()
        },
    );
    normalise(&mut want);

    let mut got = Map::new();
    for id in &ids {
        got.insert(id.clone(), port_answer(&conn, &planning, id));
    }
    let got = Value::Object(got);

    // Whole documents, key order included.
    for id in &ids {
        assert_same(&got[id], &want[id], id);
        assert_eq!(
            serde_json::to_string(&got[id]).unwrap(),
            serde_json::to_string(&want[id]).unwrap(),
            "{id}: key order or number spelling differs"
        );
    }
    assert_eq!(
        got.as_object().unwrap().len(),
        want.as_object().unwrap().len()
    );

    // The scenario has to reach every branch, or an unreached one could be lost.
    let states: std::collections::BTreeSet<&str> = ids
        .iter()
        .filter_map(|id| want[id]["verdict_state"]["state"].as_str())
        .collect();
    assert_eq!(
        states.into_iter().collect::<Vec<_>>(),
        ["absent", "failed", "passed", "unreadable", "unreviewable"]
    );
    let notes: Vec<&str> = ids
        .iter()
        .filter_map(|id| want[id]["risk_fields"]["unverified_risks_note"].as_str())
        .collect();
    for needle in [
        "could not be read",
        "PARTIAL",
        "different verify run",
        "surfacing failed: TypeError",
        "surfacing failed: UnicodeDecodeError",
        "remain UNVERIFIED",
    ] {
        assert!(
            notes.iter().any(|n| n.contains(needle)),
            "no work order reached {needle:?}"
        );
    }
    assert!(ids
        .iter()
        .any(|id| want[id]["caveat_not_run_here"].is_string()));
    assert!(ids
        .iter()
        .any(|id| want[id]["caveat_not_run_here"] != want[id]["caveat_ran_here"]));
    assert!(ids
        .iter()
        .any(|id| want[id]["attachment_pressure"].is_string()));
    assert!(ids
        .iter()
        .any(|id| want[id]["criteria_fields"]["criteria_coverage"].is_number()));
    assert!(ids
        .iter()
        .any(|id| want[id]["verdict_state"]["__error__"].is_string()));
}
