//! Parity between `EventValidator` (Python) and `ds_events::validator`.
//!
//! The same events go through the port and the verdict and the error list are compared with
//! what Python's validator answered, recorded once in `tests/golden/` (see `ds-golden`;
//! `rust/tools/regen-golden.sh` re-records it from the Python reference), with the text of a
//! JSON Schema failure normalised because the two libraries word it differently. A product of
//! dates, separators, times and offsets, and a set of UUID spellings, are compared one string
//! at a time against the recorded verdicts of the exact Python expressions the validator
//! evaluates. No Python runs in a normal `cargo test`.

use ds_events::validator::{fromisoformat_ok, uuid_ok, Validator};
use ds_golden::{golden, repo_root};
use serde_json::{json, Value};

const PY_VALIDATE: &str = r#"
import json, sys
from core.validation.event_validator import EventValidator
v = EventValidator(sys.argv[1], sys.argv[2])
out = []
for e in json.load(open(sys.argv[3], encoding='utf-8')):
    try:
        r = v.validate(e)
        out.append({"ok": r.is_valid, "errors": r.errors})
    except Exception as exc:
        out.append({"raised": type(exc).__name__})
print(json.dumps(out))
"#;

const PY_STRINGS: &str = r#"
import json, sys
from datetime import datetime
from uuid import UUID
def uuid_ok(s):
    try:
        UUID(s); return True
    except (ValueError, TypeError):
        return False
def iso_ok(s):
    try:
        datetime.fromisoformat(s.replace("Z", "+00:00")); return True
    except (ValueError, TypeError):
        return False
d = json.load(open(sys.argv[1], encoding='utf-8'))
print(json.dumps({"uuid": [uuid_ok(s) for s in d["uuid"]], "iso": [iso_ok(s) for s in d["iso"]]}))
"#;

/// A schema failure's wording differs between libraries; keep the prefix only.
fn normalise(errors: &[String]) -> Vec<String> {
    errors
        .iter()
        .map(|e| {
            if e.starts_with("Schema validation failed:") {
                "Schema validation failed:".to_string()
            } else if e.starts_with("Invalid JSON Schema:") {
                "Invalid JSON Schema:".to_string()
            } else {
                e.clone()
            }
        })
        .collect()
}

fn base_event(event_type: &str) -> Value {
    json!({
        "event_id": "123e4567-e89b-12d3-a456-426614174000",
        "event_type": event_type,
        "timestamp": "2026-02-01T10:00:00Z",
        "trace": {"project_id": "p1"},
        "severity": "info",
        "payload": {"k": 1}
    })
}

fn with(mut e: Value, key: &str, v: Value) -> Value {
    e[key] = v;
    e
}

fn without(mut e: Value, key: &str) -> Value {
    e.as_object_mut().unwrap().remove(key);
    e
}

fn events(allowed: &str) -> Vec<Value> {
    let b = || base_event(allowed);
    let mut v = vec![
        b(),
        without(b(), "event_id"),
        without(b(), "event_type"),
        without(b(), "timestamp"),
        without(b(), "trace"),
        without(b(), "severity"),
        without(b(), "payload"),
        with(b(), "event_type", json!("not.in.taxonomy")),
        with(b(), "event_type", json!("Bad Type")),
        with(b(), "event_type", json!("")),
        with(b(), "event_type", json!(null)),
        with(b(), "event_type", json!("a_b.c.d")),
        with(b(), "event_type", json!("a.B.c")),
        with(b(), "event_type", json!("a.b.c_")),
        with(b(), "event_type", json!("1a.b.c")),
        with(b(), "event_type", json!(".b.c")),
        with(b(), "event_type", json!("a.b.c.d")),
        with(b(), "event_type", json!(7)),
        with(b(), "event_type", json!(["a"])),
        with(b(), "event_type", json!(format!("{allowed}\n"))),
        with(b(), "event_id", json!("nope")),
        with(b(), "event_id", json!("")),
        with(b(), "event_id", json!(5)),
        with(
            b(),
            "event_id",
            json!("urn:uuid:123e4567-e89b-12d3-a456-426614174000"),
        ),
        with(b(), "timestamp", json!("yesterday")),
        with(b(), "timestamp", json!("")),
        with(b(), "timestamp", json!(5)),
        with(b(), "timestamp", json!("2026-02-30T10:00:00Z")),
        with(b(), "severity", json!("fatal")),
        with(b(), "severity", json!("")),
        with(b(), "severity", json!(3)),
        with(b(), "severity", json!(true)),
        with(b(), "severity", json!("critical")),
        with(b(), "trace", json!({})),
        with(b(), "trace", json!({"project_id": ""})),
        with(b(), "trace", json!({"project_id": "", "task_id": "t"})),
        with(b(), "trace", json!({"unknown_key": "x"})),
        with(b(), "trace", json!({"project_id": 5})),
        with(b(), "trace", json!("string")),
        with(b(), "trace", json!(null)),
        with(b(), "trace", json!([1])),
        with(b(), "payload", json!("not an object")),
        with(b(), "payload", json!([])),
        with(b(), "actor", json!({"actor_id": "a", "actor_type": "user"})),
        with(b(), "actor", json!({"actor_type": "robot"})),
        with(b(), "actor", json!("x")),
        with(b(), "confidence_score", json!(0.5)),
        with(b(), "confidence_score", json!(7)),
        with(b(), "confidence_score", json!("hi")),
        with(b(), "extra_top_level", json!(1)),
        json!({}),
        json!({"event_type": allowed}),
    ];
    // Every field wrongly typed at once.
    v.push(json!({"event_id": 1, "event_type": 2, "timestamp": 3, "trace": 4, "severity": 5, "payload": 6}));
    v
}

fn iso_corpus() -> Vec<String> {
    let dates = [
        "2026-02-01",
        "20260201",
        "2026-02-30",
        "2026-13-01",
        "0000-01-01",
        "2024-02-29",
        "2023-02-29",
        "2026-2-01",
        "2026-02-1",
        "2026-02-01x",
        "2100-02-29",
        "2000-02-29",
    ];
    let seps = ["", "T", " ", "t", "_", "x"];
    let times = [
        "",
        "10",
        "10:00",
        "10:00:00",
        "10:00:00.5",
        "10:00:00.123456",
        "10:00:00.1234567",
        "10:00:00,5",
        "10:00:00.",
        "1000",
        "100000",
        "100000.5",
        "10:0",
        "24:00:00",
        "10:60:00",
        "10:00:60",
        "10:00:00:5",
        "1000001",
        "10.5",
        "10:30.5",
        "1",
        "10:",
        "10:00:",
        "99:99:99",
        "10:00:00.000000",
        "10:00 :00",
    ];
    let tzs = [
        "",
        "Z",
        "+00:00",
        "+05:30",
        "-08:00",
        "+0530",
        "+05",
        "+24:00",
        "+23:59",
        "+00:99",
        "+05:30:15",
        "+05:30:15.5",
        "+5:30",
        "+05:3",
        "z",
        "+05:30junk",
        "-",
        "+",
        "+05:30:",
        "-00:00",
        "+0000",
        "+000000",
        "+23:59:59.999999",
        "+24",
    ];
    let mut out = Vec::new();
    for d in dates {
        for s in seps {
            for t in times {
                for z in tzs {
                    out.push(format!("{d}{s}{t}{z}"));
                }
            }
        }
    }
    out.push(String::new());
    out.push("2026".into());
    out.push("2026-02".into());
    out.push("2026-02-01T".into());
    out.push("T10:00:00".into());
    out
}

fn uuid_corpus() -> Vec<String> {
    [
        "123e4567-e89b-12d3-a456-426614174000",
        "123E4567-E89B-12D3-A456-426614174000",
        "{123e4567-e89b-12d3-a456-426614174000}",
        "{{123e4567-e89b-12d3-a456-426614174000}}",
        "urn:uuid:123e4567-e89b-12d3-a456-426614174000",
        "uuid:123e4567-e89b-12d3-a456-426614174000",
        "urn:123e4567-e89b-12d3-a456-426614174000",
        "123e4567e89b12d3a456426614174000",
        "123e4567-e89b-12d3-a456-42661417400",
        "123e4567-e89b-12d3-a456-4266141740000",
        "12-3e4567-e89b-12d3-a456-426614174000",
        "123e4567-e89b-12d3-a456-426614174000\n",
        " 123e4567e89b12d3a456426614174000",
        "123e4567e89b12d3a45642661417400 ",
        "+23e4567e89b12d3a456426614174000",
        "-23e4567e89b12d3a456426614174000",
        "0x3e4567e89b12d3a456426614174000",
        "0x_e4567e89b12d3a456426614174000",
        "123e4567_e89b12d3a456426614174000",
        "123e4567__89b12d3a456426614174000",
        "_23e4567e89b12d3a45642661417400_",
        "g23e4567e89b12d3a456426614174000",
        "not-a-uuid",
        "00000000-0000-0000-0000-000000000000",
        "ffffffff-ffff-ffff-ffff-ffffffffffff",
        "{",
        "}",
        "x",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect()
}

#[test]
fn validator_matches_python() {
    let root = repo_root();
    let taxonomy = root.join("docs/canonical/event_taxonomy_v1.json");
    let schema = root.join("docs/canonical/canonical_event_v1_schema.json");
    let rust = Validator::load(&taxonomy, &schema).unwrap();
    let allowed = rust.allowed_event_types()[0].to_string();

    let evs = events(&allowed);
    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        "validator",
        &json!({"events": evs}),
        |py| {
            let dir = tempfile::tempdir().unwrap();
            let file = dir.path().join("events.json");
            std::fs::write(&file, serde_json::to_vec(&evs).unwrap()).unwrap();
            let raw: Vec<Value> = serde_json::from_str(&py.run(
                PY_VALIDATE,
                &[
                    taxonomy.to_str().unwrap(),
                    schema.to_str().unwrap(),
                    file.to_str().unwrap(),
                ],
            ))
            .unwrap();
            // Python's exception class and its schema-failure wording are not the port's.
            Value::Array(
                raw.iter()
                    .map(|w| {
                        if w.get("raised").is_some() {
                            json!({"raised": "error"})
                        } else {
                            let errs: Vec<String> = w["errors"]
                                .as_array()
                                .unwrap()
                                .iter()
                                .map(|s| s.as_str().unwrap().to_string())
                                .collect();
                            json!({"ok": w["ok"], "errors": normalise(&errs)})
                        }
                    })
                    .collect(),
            )
        },
    );
    let want = want.as_array().unwrap();
    assert_eq!(want.len(), evs.len());

    let got: Vec<Value> = evs
        .iter()
        .map(|e| match rust.validate(e) {
            Ok(v) => json!({"ok": v.is_valid, "errors": normalise(&v.errors)}),
            Err(_) => json!({"raised": "error"}),
        })
        .collect();
    for (i, (g, w)) in got.iter().zip(want).enumerate() {
        assert_eq!(g, w, "event #{i} differs: {}", evs[i]);
    }
    let valid = want.iter().filter(|w| w["ok"] == json!(true)).count();
    let raised = want.iter().filter(|w| w.get("raised").is_some()).count();
    assert!(valid >= 1, "the corpus must include a valid event");
    assert!(
        evs.len() - valid - raised >= 25,
        "the corpus must include many rejections"
    );
}

/// `0`/`1` per string, in corpus order: 44,900 verdicts stay a 44,900-byte fixture.
fn bits(verdicts: impl Iterator<Item = bool>) -> String {
    verdicts.map(|b| if b { '1' } else { '0' }).collect()
}

#[test]
fn uuid_and_timestamp_grammar_match_python() {
    let uuids = uuid_corpus();
    let isos = iso_corpus();
    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        "string_grammar",
        &json!({"uuid": uuids, "iso": isos}),
        |py| {
            let dir = tempfile::tempdir().unwrap();
            let file = dir.path().join("strings.json");
            std::fs::write(
                &file,
                serde_json::to_vec(&json!({"uuid": uuids, "iso": isos})).unwrap(),
            )
            .unwrap();
            let raw: Value =
                serde_json::from_str(&py.run(PY_STRINGS, &[file.to_str().unwrap()])).unwrap();
            let col = |k: &str| {
                bits(
                    raw[k]
                        .as_array()
                        .unwrap()
                        .iter()
                        .map(|b| b.as_bool().unwrap()),
                )
            };
            json!({"uuid": col("uuid"), "iso": col("iso")})
        },
    );

    let got_uuid = bits(uuids.iter().map(|s| uuid_ok(s)));
    let want_uuid = want["uuid"].as_str().unwrap();
    let diff: Vec<_> = uuids
        .iter()
        .zip(got_uuid.chars().zip(want_uuid.chars()))
        .filter(|(_, (g, w))| g != w)
        .map(|(s, (_, w))| format!("{s:?}: python {w}"))
        .collect();
    assert!(diff.is_empty(), "uuid spellings differ: {diff:?}");

    let want_iso = want["iso"].as_str().unwrap();
    assert_eq!(want_iso.len(), isos.len());
    let mut mismatches = Vec::new();
    for (s, w) in isos.iter().zip(want_iso.chars()) {
        if fromisoformat_ok(&s.replace('Z', "+00:00")) != (w == '1') {
            mismatches.push(format!("{s:?}: python {}", w == '1'));
        }
    }
    assert!(
        mismatches.is_empty(),
        "{} of {} timestamps differ, first: {:?}",
        mismatches.len(),
        isos.len(),
        &mismatches[..mismatches.len().min(12)]
    );
    let accepted = want_iso.chars().filter(|c| *c == '1').count();
    assert!(
        accepted > 500,
        "the corpus must exercise acceptance, got {accepted}"
    );
    assert!(
        isos.len() - accepted > 500,
        "the corpus must exercise rejection"
    );
}
