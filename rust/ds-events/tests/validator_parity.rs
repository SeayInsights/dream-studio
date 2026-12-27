//! Parity between `EventValidator` (Python) and `ds_events::validator`.
//!
//! The same events go through both and the verdict and the error list are compared, with
//! the text of a JSON Schema failure normalised because the two libraries word it
//! differently. A product of dates, separators, times and offsets, and a set of UUID
//! spellings, are compared one string at a time against the exact Python expressions the
//! validator evaluates. Skipped, with a message, when no Python 3.11+ that can import
//! `core` is found; set `DS_PYTHON` to choose one.

use std::path::{Path, PathBuf};
use std::process::Command;

use ds_events::validator::{fromisoformat_ok, uuid_ok, Validator};
use serde_json::{json, Value};

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .expect("repo root")
}

fn python() -> Option<String> {
    let candidates = std::env::var("DS_PYTHON")
        .ok()
        .into_iter()
        .chain(["python3", "python", "py"].map(String::from));
    candidates.into_iter().find(|exe| {
        Command::new(exe)
            .args([
                "-c",
                "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)",
            ])
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
    })
}

fn py(exe: &str, code: &str, args: &[&str]) -> Result<String, String> {
    let out = Command::new(exe)
        .current_dir(repo_root())
        .env("PYTHONPATH", repo_root())
        .env("PYTHONIOENCODING", "utf-8")
        .args(["-c", code])
        .args(args)
        .output()
        .map_err(|e| e.to_string())?;
    if !out.status.success() {
        return Err(String::from_utf8_lossy(&out.stderr).into_owned());
    }
    Ok(String::from_utf8_lossy(&out.stdout).into_owned())
}

fn usable_python() -> Option<String> {
    let Some(exe) = python() else {
        eprintln!("skipped: no Python >= 3.11 on PATH (set DS_PYTHON)");
        return None;
    };
    match py(&exe, "import core.validation.event_validator", &[]) {
        Ok(_) => Some(exe),
        Err(e) if e.contains("ModuleNotFoundError") => {
            eprintln!("skipped: {exe} cannot import the dream-studio packages: {e}");
            None
        }
        Err(e) => panic!("python import failed: {e}"),
    }
}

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
    let Some(exe) = usable_python() else { return };
    let root = repo_root();
    let taxonomy = root.join("docs/canonical/event_taxonomy_v1.json");
    let schema = root.join("docs/canonical/canonical_event_v1_schema.json");
    let rust = Validator::load(&taxonomy, &schema).unwrap();
    let allowed = rust.allowed_event_types()[0].to_string();

    let evs = events(&allowed);
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("events.json");
    std::fs::write(&file, serde_json::to_vec(&evs).unwrap()).unwrap();
    let want: Vec<Value> = serde_json::from_str(
        &py(
            &exe,
            PY_VALIDATE,
            &[
                taxonomy.to_str().unwrap(),
                schema.to_str().unwrap(),
                file.to_str().unwrap(),
            ],
        )
        .unwrap(),
    )
    .unwrap();
    assert_eq!(want.len(), evs.len());

    let mut valid = 0;
    let mut raised = 0;
    for (i, (e, w)) in evs.iter().zip(&want).enumerate() {
        let got = match rust.validate(e) {
            Ok(v) => json!({"ok": v.is_valid, "errors": normalise(&v.errors)}),
            Err(_) => json!({"raised": "error"}),
        };
        let expect = if w.get("raised").is_some() {
            json!({"raised": "error"})
        } else {
            let errs: Vec<String> = w["errors"]
                .as_array()
                .unwrap()
                .iter()
                .map(|s| s.as_str().unwrap().to_string())
                .collect();
            json!({"ok": w["ok"], "errors": normalise(&errs)})
        };
        assert_eq!(got, expect, "event #{i} differs: {e}");
        if expect["ok"] == json!(true) {
            valid += 1;
        }
        if expect.get("raised").is_some() {
            raised += 1;
        }
    }
    assert!(valid >= 1, "the corpus must include a valid event");
    assert!(
        evs.len() - valid - raised >= 25,
        "the corpus must include many rejections"
    );
}

#[test]
fn uuid_and_timestamp_grammar_match_python() {
    let Some(exe) = usable_python() else { return };
    let uuids = uuid_corpus();
    let isos = iso_corpus();
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("strings.json");
    std::fs::write(
        &file,
        serde_json::to_vec(&json!({"uuid": uuids, "iso": isos})).unwrap(),
    )
    .unwrap();
    let want: Value =
        serde_json::from_str(&py(&exe, PY_STRINGS, &[file.to_str().unwrap()]).unwrap()).unwrap();

    for (s, w) in uuids.iter().zip(want["uuid"].as_array().unwrap()) {
        assert_eq!(uuid_ok(s), w.as_bool().unwrap(), "uuid {s:?}");
    }
    let mut accepted = 0;
    let mut mismatches = Vec::new();
    for (s, w) in isos.iter().zip(want["iso"].as_array().unwrap()) {
        let w = w.as_bool().unwrap();
        accepted += usize::from(w);
        if fromisoformat_ok(&s.replace('Z', "+00:00")) != w {
            mismatches.push(format!("{s:?}: python {w}"));
        }
    }
    assert!(
        mismatches.is_empty(),
        "{} of {} timestamps differ, first: {:?}",
        mismatches.len(),
        isos.len(),
        &mismatches[..mismatches.len().min(12)]
    );
    assert!(
        accepted > 500,
        "the corpus must exercise acceptance, got {accepted}"
    );
    assert!(
        isos.len() - accepted > 500,
        "the corpus must exercise rejection"
    );
}
