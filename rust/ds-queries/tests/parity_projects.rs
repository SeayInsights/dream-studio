//! The project, milestone, client, profile and design-brief reads against what Python printed.
//!
//! Same method as `parity.rs`: the seed (`seed.sql` plus `seed_projects.sql`, which adds the
//! projects whose "next work order" turns on every term of the ordering, and design briefs) is
//! applied to a migrated database, the Python reference (`tools/query_reference.py`) answered
//! each line once, and the answers are committed under `tests/golden/`.

mod common;

use common::{run_line, seeded_home_with_projects};
use ds_golden::golden;
use serde_json::{json, Value};

const P1: &str = "11111111-1111-4111-8111-111111111111";
const P2: &str = "22222222-2222-4222-8222-222222222222";
const P4: &str = "44444444-4444-4444-8444-444444444444";
const P5: &str = "55555555-5555-4555-8555-555555555555";
const P7: &str = "77777777-7777-4777-8777-777777777777";
const P8: &str = "88888888-8888-4888-8888-888888888888";
const P9: &str = "99999999-9999-4999-8999-999999999999";
const PA: &str = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const PB: &str = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const NOPE: &str = "00000000-dead-4000-8000-000000000000";

/// Lines the port answers.
fn answered() -> Vec<Vec<String>> {
    let mut lines: Vec<Vec<String>> = Vec::new();
    let mut add = |words: &[&str]| lines.push(words.iter().map(|w| w.to_string()).collect());
    add(&["project", "list"]);
    for status in [
        "active", "paused", "archived", "deleted", "all", "nonsense", "",
    ] {
        add(&["project", "list", "--status", status]);
    }
    add(&["project", "list", "--status=paused"]);
    add(&["project", "list", "--include-deleted"]);
    add(&["project", "list", "--include-deleted", "--status", "paused"]);
    add(&["project", "list", "--status", "all", "--include-deleted"]);
    for p in [P1, P2, P4, P5, P7, P8, P9, PA, PB, NOPE] {
        add(&["project", "status", p]);
        add(&["project", "next", p]);
        add(&["milestone", "list", p]);
        add(&["design-brief", "show", p]);
    }
    add(&["project", "status", ""]);
    add(&["design-brief", "show", "caf\u{e9} \u{1f600}"]);
    add(&["client", "list"]);
    add(&["client", "list", "--include-archived"]);
    for c in [
        "seayinsights",
        "zoe-co",
        "old-co",
        "gone-co",
        "same-a",
        "same-b",
        NOPE,
    ] {
        add(&["client", "show", c]);
    }
    add(&["profile", "list"]);
    add(&["profile", "show"]);
    lines
}

/// Lines the port must decline: options Python reads in ways this does not, or carries
/// elsewhere (`--client`, `--by-client` go through another query and another error path).
fn declined() -> Vec<Vec<String>> {
    let mut lines: Vec<Vec<String>> = Vec::new();
    let mut add = |words: &[&str]| lines.push(words.iter().map(|w| w.to_string()).collect());
    add(&["project", "list", "--client", "zoe-co"]);
    add(&["project", "list", "--by-client"]);
    add(&["project", "list", "--status"]);
    add(&["project", "list", "--stat", "paused"]);
    add(&["project", "list", "--include-deleted=1"]);
    add(&["project", "status"]);
    add(&["project", "next", P1, P2]);
    add(&["milestone", "list"]);
    add(&["client", "list", "--include-archive"]);
    add(&["client", "show"]);
    add(&["profile", "list", "extra"]);
    add(&["profile", "show", "--home", "x"]);
    add(&["design-brief", "show"]);
    lines
}

fn reference() -> Value {
    let all: Vec<Vec<String>> = answered().into_iter().chain(declined()).collect();
    let norm = |t: &str| t.replace("\r\n", "\n");
    let inputs = json!({
        "seeds": [norm(include_str!("seed.sql")), norm(include_str!("seed_projects.sql"))],
        "commands": all,
    });
    golden(
        env!("CARGO_MANIFEST_DIR"),
        "queries_projects",
        &inputs,
        |py| {
            let dir = tempfile::tempdir().unwrap();
            let db = dir.path().join("state").join("studio.db");
            std::fs::create_dir_all(db.parent().unwrap()).unwrap();
            py.bootstrap(&db);
            std::fs::create_dir_all(dir.path().join("userprofile")).unwrap();
            let scenario = dir.path().join("scenario.json");
            std::fs::write(
                &scenario,
                json!({"commands": all, "seeds": ["seed.sql", "seed_projects.sql"]}).to_string(),
            )
            .unwrap();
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
    let (_dir, home) = seeded_home_with_projects();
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
    let (_dir, home) = seeded_home_with_projects();
    for args in declined() {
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
    let fixture = reference();
    let text = fixture.to_string();
    for needle in [
        "Project not found",
        "client not found",
        "No open work orders",
        "next_command",
        "No design brief. Create one",
        "No design brief found.",
        "DRAFT \\\\u2014 not yet locked",
        "LOCKED",
        "work_order_count",
        "\\\\u00e9",
    ] {
        assert!(text.contains(needle), "the fixture never shows {needle}");
    }
}
