//! Parity between `ds usage record` / `ds gate record` in Python and `ds_doors::{usage, gate}`.
//!
//! Each scenario is a fresh home; every step is one command on a pinned clock, and after each
//! the two sides are compared on what it printed, its exit code, the rows of both canonical
//! event tables (column by column, storage class included), the row count of every other
//! table, and the text of every file in the spool. The Python side is recorded once into
//! `tests/golden/` by `rust/tools/regen-golden.sh`; no Python runs in a normal `cargo test`.
//!
//! The cases a port declines (a report token that is not a plain file name, a count past
//! `i64`, an authority that is not there) are not run through Python at all, which would write
//! where it was told to: they only assert that the port refuses and writes nothing.

mod common;

use ds_doors::gate::{self, GateReport};
use ds_doors::usage::{self, Outcome, UsageReport};
use ds_doors::{Clock, DoorError, Env, Ids};
use ds_golden::{assert_same, golden};
use rusqlite::types::ValueRef;
use rusqlite::Connection;
use serde_json::{json, Map, Value};

const REFERENCE: &str = include_str!("../tools/telemetry_reference.py");

fn at(n: usize) -> String {
    format!("2030-01-01T00:{:02}:{:02}+00:00", (n / 60) % 60, n % 60)
}

#[allow(clippy::too_many_arguments)]
fn usage_args(
    provider: &str,
    model: &str,
    session: &str,
    token: &str,
    input: i64,
    output: i64,
    cache_write: i64,
    cache_read: i64,
    project: Option<&str>,
) -> Value {
    json!({
        "provider": provider, "model": model, "session": session, "report_token": token,
        "input": input, "output": output, "cache_write": cache_write, "cache_read": cache_read,
        "project": project,
    })
}

fn gate_args(
    session: &str,
    token: &str,
    decisions: &str,
    profile: Option<&str>,
    project: Option<&str>,
) -> Value {
    json!({
        "session": session, "report_token": token, "decisions": decisions,
        "profile": profile, "project": project,
    })
}

fn scenario(steps: Vec<(&str, Value)>) -> Value {
    let steps: Vec<Value> = steps
        .into_iter()
        .enumerate()
        .map(|(i, (kind, args))| json!({"kind": kind, "at": at(i + 1), "args": args}))
        .collect();
    json!({ "steps": steps })
}

fn cell(v: ValueRef<'_>) -> String {
    match v {
        ValueRef::Null => "null".into(),
        ValueRef::Integer(i) => format!("int:{i}"),
        ValueRef::Real(f) => format!("real:{f}"),
        ValueRef::Text(t) => format!("text:{}", String::from_utf8_lossy(t)),
        ValueRef::Blob(_) => "blob".into(),
    }
}

fn snapshot(h: &common::Home) -> Value {
    let conn = Connection::open(h.db()).unwrap();
    let mut events = Map::new();
    for table in ["ai_canonical_events", "business_canonical_events"] {
        let mut stmt = conn
            .prepare(&format!("SELECT * FROM {table} ORDER BY event_id"))
            .unwrap();
        let names: Vec<String> = stmt.column_names().iter().map(|s| s.to_string()).collect();
        let mut rows = stmt.query([]).unwrap();
        let mut out = Vec::new();
        while let Some(row) = rows.next().unwrap() {
            out.push(Value::Array(
                names
                    .iter()
                    .enumerate()
                    .map(|(i, n)| {
                        let c = if n == "received_at" {
                            "<volatile>".to_string()
                        } else {
                            cell(row.get_ref(i).unwrap())
                        };
                        json!(format!("{n}={c}"))
                    })
                    .collect(),
            ));
        }
        events.insert(table.to_string(), Value::Array(out));
    }
    let mut counts = Map::new();
    let mut stmt = conn
        .prepare(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' \
             ORDER BY name",
        )
        .unwrap();
    let names: Vec<String> = stmt
        .query_map([], |r| r.get(0))
        .unwrap()
        .map(|r| r.unwrap())
        .collect();
    for name in names {
        if name == "ai_canonical_events" || name == "business_canonical_events" {
            continue;
        }
        let n: i64 = conn
            .query_row(&format!("SELECT COUNT(*) FROM \"{name}\""), [], |r| {
                r.get(0)
            })
            .unwrap();
        counts.insert(name, json!(n));
    }
    let mut spool = Map::new();
    for state in ["spool", "processing", "processed", "failed"] {
        let dir = h.spool().join(state);
        let mut files = Map::new();
        if let Ok(rd) = std::fs::read_dir(&dir) {
            let mut paths: Vec<_> = rd.filter_map(|e| e.ok()).map(|e| e.path()).collect();
            paths.sort();
            for p in paths {
                if p.is_file() && p.extension().is_some_and(|e| e == "json") {
                    files.insert(
                        p.file_name().unwrap().to_string_lossy().into_owned(),
                        json!(std::fs::read_to_string(&p).unwrap()),
                    );
                }
            }
        }
        spool.insert(state.to_string(), Value::Object(files));
    }
    json!({"events": events, "counts": counts, "spool": spool})
}

fn env_at(h: &common::Home, when: &str) -> Env {
    Env {
        db: h.db(),
        spool_root: h.spool(),
        clock: Clock::Fixed(common::clock(when)),
        ids: Ids::Random,
        cwd: None,
    }
}

fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v[k].as_str().unwrap()
}

/// One step through the port: what it printed, in the reference's shape.
fn step(h: &common::Home, st: &Value) -> Value {
    let env = env_at(h, s(st, "at"));
    let a = &st["args"];
    let ran = match s(st, "kind") {
        "usage" => usage::record(
            &env,
            &UsageReport {
                provider: s(a, "provider"),
                model: s(a, "model"),
                session_id: s(a, "session"),
                report_token: s(a, "report_token"),
                input_tokens: a["input"].as_i64().unwrap(),
                output_tokens: a["output"].as_i64().unwrap(),
                cache_creation_tokens: a["cache_write"].as_i64().unwrap(),
                cache_read_tokens: a["cache_read"].as_i64().unwrap(),
                project_id: a["project"].as_str(),
            },
        ),
        "gate" => gate::record(
            &env,
            &GateReport {
                session_id: s(a, "session"),
                report_token: s(a, "report_token"),
                decisions: s(a, "decisions"),
                profile: a["profile"].as_str(),
                project_id: a["project"].as_str(),
            },
        ),
        other => panic!("unknown step {other}"),
    };
    let (stdout, stderr, code): (Vec<String>, Vec<String>, i32) = match ran {
        Ok(Outcome::Recorded(text)) => (vec![text], vec![], 0),
        Ok(Outcome::Rejected(msg)) => (vec![], vec![msg], 2),
        Err(DoorError::Refused(why)) => (vec![], vec![format!("PORT-REFUSED {why}")], 1),
        Err(e) => (vec![], vec![format!("PORT-REFUSED {e}")], 1),
    };
    json!({"stdout": stdout, "stderr": stderr, "code": code, "snapshot": snapshot(h)})
}

fn check(name: &str, scenario: &Value) {
    let h = common::new_home();
    let got: Vec<Value> = scenario["steps"]
        .as_array()
        .unwrap()
        .iter()
        .map(|st| step(&h, st))
        .collect();
    let want = golden(env!("CARGO_MANIFEST_DIR"), name, scenario, |py| {
        let (printed, _home) = common::run_reference(py, REFERENCE, scenario);
        serde_json::from_str(&printed)
            .unwrap_or_else(|e| panic!("reference output is JSON: {e}: {printed:.300}"))
    });
    let want = want["steps"].as_array().unwrap();
    assert_eq!(got.len(), want.len(), "{name}: step count");
    for (i, (g, w)) in got.iter().zip(want).enumerate() {
        for key in ["stdout", "stderr", "code", "snapshot"] {
            assert_same(&g[key], &w[key], &format!("{name} step {i} {key}"));
        }
    }
}

const SONNET5: &str = "claude-sonnet-5";

#[test]
fn usage_prices_and_stores_a_turn() {
    let sc = scenario(vec![
        (
            "usage",
            usage_args(
                "claude",
                "claude-sonnet-4-6",
                "sess-1",
                "tok-1",
                1200,
                345,
                10,
                20,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-5",
                "sess-1",
                "tok-2",
                1_000_000,
                500_000,
                0,
                250_000,
                Some("proj-1"),
            ),
        ),
        // The same report again: the same spool file, no second row.
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-5",
                "sess-1",
                "tok-2",
                1_000_000,
                500_000,
                0,
                250_000,
                Some("proj-1"),
            ),
        ),
        // A different report under the same token overwrites the file and is ignored by ingest.
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-5",
                "sess-1",
                "tok-2",
                7,
                7,
                7,
                7,
                Some("proj-1"),
            ),
        ),
        (
            "usage",
            usage_args(
                "codex",
                "claude-fable-5-1",
                "sess-2",
                "tok-3",
                0,
                0,
                0,
                5,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "codex",
                "claude-haiku-3-5",
                "sess-2",
                "tok-4",
                5,
                0,
                0,
                0,
                None,
            ),
        ),
    ]);
    check("telemetry_usage_priced", &sc);
}

#[test]
fn usage_model_naming_and_missing_rates() {
    let sc = scenario(vec![
        // No rate: unpriced, null cost.
        (
            "usage",
            usage_args("ollama", "llama3:8b", "s", "m-1", 10, 10, 0, 0, None),
        ),
        (
            "usage",
            usage_args("grok", "unspecified", "s", "m-2", 10, 10, 0, 0, None),
        ),
        (
            "usage",
            usage_args("grok", "unknown", "s", "m-3", 10, 10, 0, 0, None),
        ),
        // The exact-match sentinels are case-sensitive; this one is simply not in the table.
        (
            "usage",
            usage_args("grok", "Unknown", "s", "m-4", 10, 10, 0, 0, None),
        ),
        // A date suffix, case and padding are normalised for the lookup, not for storage.
        (
            "usage",
            usage_args(
                "claude",
                "claude-haiku-4-5-20251001",
                "s",
                "m-5",
                100,
                100,
                0,
                0,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "  CLAUDE-OPUS-5  ",
                "s",
                "m-6",
                100,
                100,
                0,
                0,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-haiku-4-5-2025100",
                "s",
                "m-7",
                100,
                100,
                0,
                0,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-haiku-4-5-202510011",
                "s",
                "m-8",
                100,
                100,
                0,
                0,
                None,
            ),
        ),
        // `\d` is any Unicode decimal digit in Python: Arabic-Indic digits are a date suffix.
        (
            "usage",
            usage_args(
                "claude",
                "claude-haiku-4-5-\u{662}\u{660}\u{662}\u{665}\u{661}\u{660}\u{660}\u{661}",
                "s",
                "m-9",
                100,
                100,
                0,
                0,
                None,
            ),
        ),
        // U+212A KELVIN SIGN lower-cases to an ASCII k.
        (
            "usage",
            usage_args(
                "claude",
                "claude-hai\u{212a}u-4-5",
                "s",
                "m-10",
                100,
                100,
                0,
                0,
                None,
            ),
        ),
        // Non-ASCII names are stored and printed as given (escaped in the summary only).
        (
            "usage",
            usage_args(
                "local",
                "mod\u{e8}le-\u{6a21}\u{578b}-\u{1f600}",
                "sess-\u{fc}",
                "m-11",
                3,
                4,
                0,
                0,
                Some("proj-\u{e9}"),
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-4-8-20251101",
                "s",
                "m-12",
                1,
                1,
                1,
                1,
                None,
            ),
        ),
        (
            "usage",
            usage_args("claude", "claude-sonnet-4", "s", "m-13", 1, 1, 1, 1, None),
        ),
        (
            "usage",
            usage_args("claude", "claude-opus-4", "s", "m-14", 1, 1, 1, 1, None),
        ),
    ]);
    check("telemetry_usage_models", &sc);
}

#[test]
fn usage_float_formatting_and_rounding() {
    let sc = scenario(vec![
        // 10 tokens at $3 / MTok: 3e-05, an exponent in Python's repr.
        (
            "usage",
            usage_args("claude", "claude-sonnet-4-6", "s", "f-1", 10, 0, 0, 0, None),
        ),
        // 1 token at $3: 3e-06.
        (
            "usage",
            usage_args("claude", "claude-sonnet-4-6", "s", "f-2", 1, 0, 0, 0, None),
        ),
        // Below half a millionth rounds to 0.0.
        (
            "usage",
            usage_args("claude", "claude-haiku-3-5", "s", "f-3", 0, 0, 0, 1, None),
        ),
        // 3125 tokens at $2.50: 0.0078125, an exact tie that round() sends to the even digit.
        (
            "usage",
            usage_args("claude", SONNET5, "s", "f-4", 0, 0, 3125, 0, None),
        ),
        // 9375 at $2.50: 0.0234375, a tie that rounds up to the even digit.
        (
            "usage",
            usage_args("claude", SONNET5, "s", "f-5", 0, 0, 9375, 0, None),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-4-1",
                "s",
                "f-6",
                123_456_789,
                98_765_432,
                1_234_567,
                7_654_321,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-fable-5-1",
                "s",
                "f-7",
                i64::MAX,
                i64::MAX,
                i64::MAX,
                i64::MAX,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-fable-5-1",
                "s",
                "f-8",
                9_007_199_254_740_993,
                1,
                0,
                0,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-5",
                "s",
                "f-9",
                333_333,
                666_667,
                111,
                222,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-5",
                "s",
                "f-10",
                99_999,
                0,
                0,
                0,
                None,
            ),
        ),
    ]);
    check("telemetry_usage_floats", &sc);
}

#[test]
fn usage_validation_and_order_of_refusals() {
    let long = |n: usize| "p".repeat(n);
    let sc = scenario(vec![
        (
            "usage",
            usage_args("claude", "claude-opus-5", "s", "v-1", 0, 0, 0, 0, None),
        ),
        (
            "usage",
            usage_args("claude", "claude-opus-5", "s", "v-2", -1, 5, 0, 0, None),
        ),
        (
            "usage",
            usage_args("claude", "claude-opus-5", "s", "v-3", 5, -1, 0, 0, None),
        ),
        (
            "usage",
            usage_args("claude", "claude-opus-5", "s", "v-4", 5, 5, -1, 0, None),
        ),
        (
            "usage",
            usage_args("claude", "claude-opus-5", "s", "v-5", 5, 5, 0, -1, None),
        ),
        // All four wrong: the first label is the one named.
        (
            "usage",
            usage_args("claude", "claude-opus-5", "s", "v-6", -1, -1, -1, -1, None),
        ),
        (
            "usage",
            usage_args("", "claude-opus-5", "s", "v-7", 5, 5, 0, 0, None),
        ),
        (
            "usage",
            usage_args("   ", "claude-opus-5", "s", "v-8", 5, 5, 0, 0, None),
        ),
        (
            "usage",
            usage_args(&long(65), "claude-opus-5", "s", "v-9", 5, 5, 0, 0, None),
        ),
        (
            "usage",
            usage_args(&long(64), "claude-opus-5", "s", "v-10", 5, 5, 0, 0, None),
        ),
        (
            "usage",
            usage_args("claude", &long(257), "s", "v-11", 5, 5, 0, 0, None),
        ),
        (
            "usage",
            usage_args("claude", &long(256), "s", "v-12", 5, 5, 0, 0, None),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-5",
                &long(129),
                "v-13",
                5,
                5,
                0,
                0,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-5",
                &long(128),
                "v-14",
                5,
                5,
                0,
                0,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-5",
                "s",
                &"t".repeat(81),
                5,
                5,
                0,
                0,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-5",
                "s",
                &"t".repeat(80),
                5,
                5,
                0,
                0,
                None,
            ),
        ),
        (
            "usage",
            usage_args("claude", "claude-opus-5", "s", "", 5, 5, 0, 0, None),
        ),
        (
            "usage",
            usage_args("claude", "claude-opus-5", "s", "v-15", 5, 5, 0, 0, Some("")),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-5",
                "s",
                "v-16",
                5,
                5,
                0,
                0,
                Some(&long(129)),
            ),
        ),
        // Control characters inside are refused; the same at either end are stripped first.
        (
            "usage",
            usage_args("cla\tude", "claude-opus-5", "s", "v-17", 5, 5, 0, 0, None),
        ),
        (
            "usage",
            usage_args(
                "cla\u{7f}ude",
                "claude-opus-5",
                "s",
                "v-18",
                5,
                5,
                0,
                0,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "\u{1c}claude\u{1f}",
                "claude-opus-5",
                "s",
                "v-19",
                5,
                5,
                0,
                0,
                None,
            ),
        ),
        (
            "usage",
            usage_args(
                "\u{a0}claude\u{2003}",
                "claude-opus-5",
                "s",
                "v-20",
                5,
                5,
                0,
                0,
                None,
            ),
        ),
        (
            "usage",
            usage_args("claude", "claude\nopus", "s", "v-21", 5, 5, 0, 0, None),
        ),
        (
            "usage",
            usage_args(
                "claude",
                "claude-opus-5",
                "se\u{0}ss",
                "v-22",
                5,
                5,
                0,
                0,
                None,
            ),
        ),
        // Two things wrong at once: the provider is named, not the counts.
        (
            "usage",
            usage_args("", "claude-opus-5", "s", "v-23", -5, 0, 0, 0, None),
        ),
        // Padding on the token is stripped before it names the file.
        (
            "usage",
            usage_args("claude", "claude-opus-5", "s", "  v-24  ", 5, 5, 0, 0, None),
        ),
    ]);
    check("telemetry_usage_validation", &sc);
}

fn decision(tool: &str, shape: &str, decision: &str, confirmed: bool) -> String {
    json!({"tool": tool, "argument_shape": shape, "decision": decision, "owner_confirmed": confirmed})
        .to_string()
}

#[test]
fn gate_counts_and_stores_decisions() {
    let two = format!(
        "[{}, {}]",
        decision("Read", "read_files", "allow", false),
        decision("Bash", "run_commands", "deny", true)
    );
    let all = format!(
        "[{}]",
        [
            "read_files",
            "edit_files",
            "run_commands",
            "network",
            "git_commit",
            "git_push",
            "dream_studio",
            "agent_tools",
            "handoffs",
            "connections",
            "unknown",
        ]
        .iter()
        .enumerate()
        .map(|(i, shape)| decision(
            &format!("tool-{i}"),
            shape,
            if i % 3 == 0 { "deny" } else { "allow" },
            i % 2 == 0
        ))
        .collect::<Vec<_>>()
        .join(", ")
    );
    let sixty_four = format!(
        "[{}]",
        (0..64)
            .map(|_| decision("Read", "read_files", "allow", false))
            .collect::<Vec<_>>()
            .join(",")
    );
    let sc = scenario(vec![
        ("gate", gate_args("sess-1", "g-1", &two, Some("builder"), Some("proj-1"))),
        // A retry is the same event.
        ("gate", gate_args("sess-1", "g-1", &two, Some("builder"), Some("proj-1"))),
        ("gate", gate_args("sess-1", "g-2", &two, None, None)),
        ("gate", gate_args("sess-2", "g-3", &all, Some("reviewer"), None)),
        ("gate", gate_args("sess-2", "g-4", &sixty_four, Some("research"), None)),
        ("gate", gate_args("sess-2", "g-5", &two, Some("custom"), None)),
        // JSON spelling is not the text that is stored: whitespace, key order, escapes.
        (
            "gate",
            gate_args(
                "sess-3",
                "g-6",
                " [ { \"owner_confirmed\" : true , \"decision\":\"allow\", \"argument_shape\" : \"network\", \"tool\": \"Web\\u00e9 \\ud83d\\ude00\" } ] ",
                None,
                None,
            ),
        ),
        // A repeated key keeps the last value.
        (
            "gate",
            gate_args(
                "sess-3",
                "g-7",
                r#"[{"tool":"A","tool":"B","argument_shape":"unknown","decision":"deny","owner_confirmed":false}]"#,
                None,
                None,
            ),
        ),
        // The tool is stripped.
        ("gate", gate_args("sess-3", "g-8", r#"[{"tool":"  Read\t ","argument_shape":"unknown","decision":"deny","owner_confirmed":false}]"#, None, None)),
    ]);
    check("telemetry_gate_stored", &sc);
}

#[test]
fn gate_refusals_and_their_order() {
    let ok = decision("Read", "read_files", "allow", false);
    let one = format!("[{ok}]");
    let item = |body: &str| format!("[{body}]");
    let sixty_five = format!(
        "[{}]",
        (0..65).map(|_| ok.clone()).collect::<Vec<_>>().join(",")
    );
    let sc = scenario(vec![
        ("gate", gate_args("s", "r-1", "not json", None, None)),
        ("gate", gate_args("s", "r-2", "", None, None)),
        ("gate", gate_args("s", "r-3", "{}", None, None)),
        ("gate", gate_args("s", "r-4", "null", None, None)),
        ("gate", gate_args("s", "r-5", "\"[]\"", None, None)),
        ("gate", gate_args("s", "r-6", "[]", None, None)),
        ("gate", gate_args("s", "r-7", "[NaN]", None, None)),
        ("gate", gate_args("s", "r-8", "[1,]", None, None)),
        ("gate", gate_args("s", "r-9", "\u{feff}[]", None, None)),
        ("gate", gate_args("s", "r-10", &sixty_five, None, None)),
        ("gate", gate_args("s", "r-11", "[1]", None, None)),
        ("gate", gate_args("s", "r-12", "[[]]", None, None)),
        ("gate", gate_args("s", "r-13", &item("{}"), None, None)),
        (
            "gate",
            gate_args(
                "s",
                "r-14",
                &item(r#"{"tool":"T","argument_shape":"unknown","decision":"allow"}"#),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-15",
                &item(
                    r#"{"tool":"T","argument_shape":"unknown","decision":"allow","owner_confirmed":true,"extra":1}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-16",
                &item(
                    r#"{"tool":1,"argument_shape":"unknown","decision":"allow","owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-17",
                &item(
                    r#"{"tool":"T","argument_shape":null,"decision":"allow","owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-18",
                &item(
                    r#"{"tool":"T","argument_shape":"unknown","decision":true,"owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-19",
                &item(
                    r#"{"tool":"T","argument_shape":"unknown","decision":"allow","owner_confirmed":"yes"}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-20",
                &item(
                    r#"{"tool":"T","argument_shape":"unknown","decision":"allow","owner_confirmed":1}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-21",
                &item(
                    r#"{"tool":"T","argument_shape":"unknown","decision":"allow","owner_confirmed":null}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-22",
                &item(
                    r#"{"tool":"T","argument_shape":"shell","decision":"allow","owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-23",
                &item(
                    r#"{"tool":"T","argument_shape":"unknown","decision":"ask","owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-24",
                &item(
                    r#"{"tool":"","argument_shape":"unknown","decision":"allow","owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-25",
                &item(&format!(
                    r#"{{"tool":"{}","argument_shape":"unknown","decision":"allow","owner_confirmed":true}}"#,
                    "t".repeat(129)
                )),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-26",
                &item(&format!(
                    r#"{{"tool":"{}","argument_shape":"unknown","decision":"allow","owner_confirmed":true}}"#,
                    "t".repeat(128)
                )),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-27",
                &item(
                    r#"{"tool":"a\u0000b","argument_shape":"unknown","decision":"allow","owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        // Shape and decision are exact: no strip, no case folding.
        (
            "gate",
            gate_args(
                "s",
                "r-28",
                &item(
                    r#"{"tool":"T","argument_shape":"Unknown","decision":"allow","owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-29",
                &item(
                    r#"{"tool":"T","argument_shape":"unknown ","decision":"allow","owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-30",
                &item(
                    r#"{"tool":"T","argument_shape":"unknown","decision":"ALLOW","owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        // The first bad decision is the one named; the order of the checks inside one.
        (
            "gate",
            gate_args("s", "r-31", &format!("[{ok}, 5, {{}}]"), None, None),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-32",
                &item(
                    r#"{"tool":"","argument_shape":"nope","decision":"maybe","owner_confirmed":"?"}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-33",
                &item(
                    r#"{"tool":"","argument_shape":"nope","decision":"maybe","owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        (
            "gate",
            gate_args(
                "s",
                "r-34",
                &item(
                    r#"{"tool":"","argument_shape":"unknown","decision":"maybe","owner_confirmed":true}"#,
                ),
                None,
                None,
            ),
        ),
        // Everything outside the decisions.
        ("gate", gate_args("", "r-35", &one, None, None)),
        ("gate", gate_args("s", "", &one, None, None)),
        ("gate", gate_args("s", "r-36", &one, Some(""), None)),
        ("gate", gate_args("s", "r-37", &one, Some("admin"), None)),
        ("gate", gate_args("s", "r-38", &one, Some("Builder"), None)),
        (
            "gate",
            gate_args("s", "r-39", &one, Some(" builder "), None),
        ),
        ("gate", gate_args("s", "r-40", &one, None, Some(""))),
        (
            "gate",
            gate_args("s", "r-41", &one, None, Some(&"p".repeat(129))),
        ),
        // The decisions are read first: a bad JSON text hides a bad session, a bad session a bad profile.
        ("gate", gate_args("", "r-42", "oops", Some("admin"), None)),
        ("gate", gate_args("", "r-43", &one, Some("admin"), None)),
        ("gate", gate_args("s", "r-44", "[]", Some("admin"), None)),
        (
            "gate",
            gate_args("s", "r-45", &one, Some("admin"), Some("")),
        ),
        ("gate", gate_args("s", "r-46", &one, None, None)),
    ]);
    check("telemetry_gate_refusals", &sc);
}

fn u(token: &str, input: i64) -> UsageReport<'_> {
    UsageReport {
        provider: "claude",
        model: "claude-opus-5",
        session_id: "s",
        report_token: token,
        input_tokens: input,
        output_tokens: 0,
        cache_creation_tokens: 0,
        cache_read_tokens: 0,
        project_id: None,
    }
}

fn g<'a>(token: &'a str, decisions: &'a str) -> GateReport<'a> {
    GateReport {
        session_id: "s",
        report_token: token,
        decisions,
        profile: None,
        project_id: None,
    }
}

/// What the port declines it declines before it writes: nothing in the spool, no row.
#[test]
fn what_the_port_declines_it_declines_before_writing() {
    let h = common::new_home();
    let env = env_at(&h, "2030-01-01T00:00:01+00:00");
    for token in [
        "../escape",
        "a/b",
        "a\\b",
        "c:evil",
        "sp ace",
        "t\u{e9}",
        "NUL",
        "nul.txt",
        "com1",
        "LPT9.x",
        "a*b",
        "a?b",
        "a|b",
        "a\"b",
        "a<b",
    ] {
        assert!(
            matches!(
                usage::record(&env, &u(token, 5)),
                Err(DoorError::Refused(_))
            ),
            "usage declines {token:?}"
        );
    }
    // Names Windows does not reserve are carried.
    for token in ["com0", "COM", "console", "nul0", "a.b-c_d", ".hidden", "x."] {
        assert!(
            matches!(usage::record(&env, &u(token, 5)), Ok(Outcome::Recorded(_))),
            "usage carries {token:?}"
        );
    }
    let ok = decision("Read", "read_files", "allow", false);
    let one = format!("[{ok}]");
    assert!(matches!(
        gate::record(&env, &g("../escape", &one)),
        Err(DoorError::Refused(_))
    ));
    assert!(matches!(
        gate::record(
            &env,
            &g(
                "g-1",
                &format!("{}{}{}", "[".repeat(101), "]".repeat(101), "")
            )
        ),
        Err(DoorError::Refused(_))
    ));
    // 4,301 digits is a ValueError in CPython that is not a JSONDecodeError.
    assert!(matches!(
        gate::record(&env, &g("g-2", &format!("[{}]", "9".repeat(4301)))),
        Err(DoorError::Refused(_))
    ));
    // A lone surrogate escape is a string Rust cannot hold.
    assert!(matches!(
        gate::record(&env, &g("g-3", r#"["\ud800"]"#)),
        Err(DoorError::Refused(_))
    ));
    // Only the seven carried tokens ever reached the spool, and each was ingested.
    let files = |state: &str| {
        std::fs::read_dir(h.spool().join(state))
            .map(|rd| rd.filter_map(|e| e.ok()).count())
            .unwrap_or(0)
    };
    assert_eq!(files("spool"), 0);
    assert_eq!(
        files("processed"),
        7,
        "every refusal happened before a write"
    );
    assert_eq!(files("failed"), 0);
    let none = common::new_home();
    std::fs::remove_file(none.db()).unwrap();
    let env2 = env_at(&none, "2030-01-01T00:00:01+00:00");
    assert!(matches!(
        usage::record(&env2, &u("x", 5)),
        Err(DoorError::Refused(_))
    ));
    assert!(matches!(
        gate::record(&env2, &g("x", &one)),
        Err(DoorError::Refused(_))
    ));
    assert!(
        !none.spool().join("spool").exists()
            || std::fs::read_dir(none.spool().join("spool"))
                .unwrap()
                .count()
                == 0
    );
}

/// The number-formatting helper the spool writer uses, against the one `ds-authority` tests
/// over every shape of double: the two must agree on the spelling of a float.
#[test]
fn float_spelling_agrees_with_the_text_helper_tested_against_python() {
    let mut x: u64 = 0x9e3779b97f4a7c15;
    let mut next = || {
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        x
    };
    let mut checked = 0;
    for _ in 0..20_000 {
        let f = f64::from_bits(next());
        if !f.is_finite() {
            continue;
        }
        assert_eq!(
            ds_events::pyjson::float_repr(f),
            ds_authority::pytext::repr_float(f),
            "float {f:e}"
        );
        checked += 1;
    }
    for e in -30..30 {
        for m in [1.0, 1.5, 9.999, 123456.789, 0.1, 2.5] {
            let f = m * 10f64.powi(e);
            assert_eq!(
                ds_events::pyjson::float_repr(f),
                ds_authority::pytext::repr_float(f),
                "float {f:e}"
            );
            checked += 1;
        }
    }
    assert!(checked > 20_000);
}
