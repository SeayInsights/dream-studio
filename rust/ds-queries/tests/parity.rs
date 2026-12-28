//! The query commands against what Python printed for the same command lines.
//!
//! A migrated database is seeded with `seed.sql` (unicode, NULLs, long text, ties in every
//! ordering). The Python reference (`tools/query_reference.py`: `ds --home H ...` with Python
//! forced) answered every line below once, and the answers are committed under `tests/golden/`
//! (`rust/tools/regen-golden.sh`); this compares the port with them, byte for byte (the
//! Windows CRLF of a text stream is normalised in both, and checked by the router install
//! check, which runs the two implementations side by side). A line Rust declines must be one
//! the fixture shows Python answering differently from what an argument parser of this strictness
//! could reproduce: it is asserted to be declined, not compared.

mod common;

use std::path::Path;

use common::{run_line, seeded_home};
use ds_golden::golden;
use serde_json::{json, Value};

fn work_order(n: u32) -> String {
    format!("00000001-0000-4000-8000-{n:012}")
}

const P1: &str = "11111111-1111-4111-8111-111111111111";
const P2: &str = "22222222-2222-4222-8222-222222222222";
const NOPE: &str = "00000000-dead-4000-8000-000000000000";

/// Lines the port answers.
fn answered() -> Vec<Vec<String>> {
    let mut lines: Vec<Vec<String>> = Vec::new();
    let mut add = |words: &[&str]| lines.push(words.iter().map(|w| w.to_string()).collect());
    add(&["work-order", "list"]);
    add(&["work-order", "list", "--project", P1]);
    add(&["work-order", "list", "--status", "created"]);
    add(&["work-order", "list", "--project", P1, "--status", "created"]);
    add(&["work-order", "list", "--status", "created", "--project", P1]);
    add(&["work-order", "list", "--status=closed"]);
    add(&["work-order", "list", &format!("--project={P1}")]);
    add(&["work-order", "list", "--project", NOPE]);
    add(&["work-order", "list", "--status", ""]);
    add(&["work-order", "list", "--project="]);
    add(&["work-order", "list", "--project", P2]);
    for n in [1, 2, 3, 8, 11] {
        add(&["work-order", "tasks", &work_order(n)]);
        add(&["work-order", "tasks", &work_order(n), "-v"]);
    }
    add(&["work-order", "tasks", "--verbose", &work_order(1)]);
    add(&["work-order", "tasks", NOPE]);
    add(&["work-order", "tasks", NOPE, "--verbose"]);
    add(&["work-order", "tasks", ""]);
    for n in [1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12] {
        add(&["work-order", "show", &work_order(n)]);
    }
    add(&["work-order", "show", NOPE]);
    add(&["task", "list", &work_order(1)]);
    add(&["task", "list", &work_order(8), "--verbose"]);
    add(&["task", "list", &work_order(8), "-v"]);
    add(&["task", "list", NOPE]);
    lines
}

/// Lines the port must decline: spellings argparse reads differently, and a work order
/// whose stored amendment Python cannot read back.
fn declined() -> Vec<Vec<String>> {
    let mut lines: Vec<Vec<String>> = Vec::new();
    let mut add = |words: &[&str]| lines.push(words.iter().map(|w| w.to_string()).collect());
    add(&["work-order", "show", &work_order(10)]);
    add(&["work-order", "list", "--proj", P1]);
    add(&[
        "work-order",
        "list",
        "--status",
        "created",
        "--status",
        "closed",
    ]);
    add(&["work-order", "list", "--status"]);
    add(&["work-order", "list", "--status", "-x"]);
    add(&["work-order", "list", &work_order(1)]);
    add(&["work-order", "tasks"]);
    add(&["work-order", "tasks", &work_order(1), &work_order(2)]);
    add(&["work-order", "show", "--graph"]);
    add(&["work-order", "show", &work_order(1), "--project", P1]);
    add(&["work-order", "tasks", &work_order(1), "-vv"]);
    add(&["work-order", "list", "--home", "x"]);
    add(&["work-order", "tasks", "--", &work_order(1)]);
    lines
}

fn reference() -> Value {
    let all: Vec<Vec<String>> = answered().into_iter().chain(declined()).collect();
    // The digest covers the seed as LF text: a Windows checkout may have made it CRLF.
    let seed = include_str!("seed.sql").replace("\r\n", "\n");
    let inputs = json!({"seed": seed, "commands": all});
    golden(
        env!("CARGO_MANIFEST_DIR"),
        "queries_work_order",
        &inputs,
        |py| {
            let dir = tempfile::tempdir().unwrap();
            let db = dir.path().join("state").join("studio.db");
            std::fs::create_dir_all(db.parent().unwrap()).unwrap();
            py.bootstrap(&db);
            std::fs::create_dir_all(dir.path().join("userprofile")).unwrap();
            let scenario = dir.path().join("scenario.json");
            std::fs::write(&scenario, json!({ "commands": all }).to_string()).unwrap();
            let out = py.script(
                "rust/ds-queries/tools/query_reference.py",
                &[scenario.to_str().unwrap(), dir.path().to_str().unwrap()],
            );
            serde_json::from_str(&out).expect("the reference prints JSON")
        },
    )
}

fn find<'a>(fixture: &'a Value, args: &[String]) -> &'a Value {
    fixture
        .as_array()
        .unwrap()
        .iter()
        .find(|e| e["args"] == json!(args))
        .unwrap_or_else(|| panic!("no recorded answer for {args:?}"))
}

#[test]
fn every_answered_line_is_what_python_printed() {
    let fixture = reference();
    let (_dir, home) = seeded_home();
    for args in answered() {
        let want = find(&fixture, &args);
        let got = run_line(&home, &args)
            .unwrap_or_else(|| panic!("{args:?} was declined; Python answered it"));
        assert_eq!(
            got.stdout.replace("\r\n", "\n"),
            want["stdout"].as_str().unwrap(),
            "{args:?}: stdout"
        );
        assert_eq!(
            i64::from(got.code),
            want["code"].as_i64().unwrap(),
            "{args:?}: exit code"
        );
    }
}

#[test]
fn every_declined_line_is_declined() {
    let fixture = reference();
    let (_dir, home) = seeded_home();
    for args in declined() {
        // The reference answered it (even if with an error); the port steps aside.
        let _ = find(&fixture, &args);
        assert_eq!(
            run_line(&home, &args),
            None,
            "{args:?} must be left to Python"
        );
    }
}

#[test]
fn the_fixture_exercises_what_it_claims() {
    // A guard against a fixture that passes by being trivial: the cases the seed was built
    // for appear in what Python printed.
    let fixture = reference();
    let text = fixture.to_string();
    for needle in [
        "\\\\u00e9",                       // unicode escaped, not raw
        "\\\\ud83d\\\\ude00",              // a surrogate pair
        "\\\\u007f",                       // DEL is escaped too
        "payload could not be parsed",     // an unreadable amendment
        "\\\"status\\\": \\\"missing\\\"", // a dependency whose other end is gone
        "Work order not found",
        "\\\"why\\\"",
        "[~]",
        "[x]",
    ] {
        assert!(text.contains(needle), "the fixture never shows {needle}");
    }
    let _: &Path = Path::new(".");
}
