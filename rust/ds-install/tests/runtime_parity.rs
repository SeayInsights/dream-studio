//! Parity between `ds update` / `ds repair` (`interfaces/cli/commands/system_health.py`) and
//! `ds_install::runtime`.
//!
//! Each scenario is a tree and a list of steps. Python runs them (`tools/runtime_reference.py`,
//! recorded into `tests/golden/runtime_*.json` by `rust/tools/regen-golden.sh`) and the port
//! runs them on a copy of the same tree. Compared: what each step printed and its exit code. A
//! step marked `declines` is one Python answers (and, for `update`, writes the marker on) that the
//! port must decline, writing nothing. Where Python raises, the port must decline too.

use std::fs;
use std::path::{Path, PathBuf};

use ds_golden::golden;
use ds_install::runtime::{repair_plan, update};
use ds_install::{dumps_sorted, Declined};
use serde_json::{json, Value};

const REFERENCE: &str = include_str!("../tools/runtime_reference.py");

fn root_of(dir: &tempfile::TempDir) -> PathBuf {
    let canonical = fs::canonicalize(dir.path()).unwrap();
    let text = canonical.to_string_lossy();
    PathBuf::from(text.strip_prefix(r"\\?\").unwrap_or(&text).to_string())
}

/// `files`: name -> text, or `{"hex": "..."}` for bytes; `dirs`: directories to make.
fn build(root: &Path, tree: &Value) {
    for dir in tree["dirs"].as_array().into_iter().flatten() {
        fs::create_dir_all(root.join(dir.as_str().unwrap())).unwrap();
    }
    for (name, content) in tree["files"].as_object().into_iter().flatten() {
        let path = root.join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        let bytes = match content.get("hex").and_then(Value::as_str) {
            Some(hex) => (0..hex.len())
                .step_by(2)
                .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
                .collect(),
            None => content.as_str().unwrap().as_bytes().to_vec(),
        };
        fs::write(path, bytes).unwrap();
    }
}

fn at(root: &Path, text: &str) -> PathBuf {
    match text.strip_prefix('@') {
        Some(rest) => PathBuf::from(format!("{}{}", root.display(), rest)),
        None => PathBuf::from(text),
    }
}

fn step(cmd: &str, extra: Value) -> Value {
    let mut base = json!({"cmd": cmd, "home": "@/h"});
    if cmd == "update" {
        base["source"] = json!("@/src");
    }
    for (k, v) in extra.as_object().unwrap() {
        base[k] = v.clone();
    }
    base
}

fn marker(root: &Path) -> Value {
    fs::read(root.join("h/state/installed-version"))
        .map(|b| json!(String::from_utf8_lossy(&b)))
        .unwrap_or(Value::Null)
}

fn scenarios() -> Vec<(&'static str, Value, Vec<Value>)> {
    let tree = |version: Option<&str>, marker: Option<&str>| {
        let mut files = serde_json::Map::new();
        if let Some(v) = version {
            files.insert("src/VERSION".into(), json!(v));
        }
        if let Some(m) = marker {
            files.insert("h/state/installed-version".into(), json!(m));
        }
        json!({"files": files, "dirs": ["h"]})
    };
    let dry = || step("update", json!({"dry_run": true}));
    let plain = || step("update", json!({}));
    let mut s: Vec<(&'static str, Value, Vec<Value>)> = vec![];
    s.push((
        "update_already_current",
        tree(Some("155\n"), Some("155 0123456789abcdef\n")),
        vec![plain(), dry()],
    ));
    s.push((
        "update_a_bare_version_marker_is_current",
        tree(Some("155\n"), Some("155")),
        vec![plain()],
    ));
    s.push((
        "update_a_marker_in_crlf_with_two_fields",
        tree(Some("155"), Some("155\r\nabc\r\n")),
        vec![plain()],
    ));
    s.push((
        "update_drift_dry_run",
        tree(Some("155\n"), Some("154 deadbeef\n")),
        vec![dry()],
    ));
    s.push((
        "update_no_marker_dry_run",
        tree(Some("155\n"), None),
        vec![dry()],
    ));
    s.push((
        "update_a_marker_of_only_white_space_is_no_marker",
        tree(Some("155\n"), Some("  \n\t\n")),
        vec![dry()],
    ));
    s.push((
        "update_without_a_version_file",
        json!({"files": {}, "dirs": ["h", "src"]}),
        vec![plain(), dry()],
    ));
    s.push((
        "update_an_empty_version_file",
        tree(Some(""), Some("155 abc")),
        vec![dry()],
    ));
    s.push((
        "update_version_with_surrounding_unicode_space",
        tree(Some("\u{a0} 155 \u{2003}\n"), Some("155")),
        vec![plain()],
    ));
    s.push((
        "update_marker_with_unicode_space_between_fields",
        tree(Some("155"), Some("154\u{3000}abc")),
        vec![dry()],
    ));
    s.push((
        "update_a_version_directory_is_no_version_file",
        json!({"files": {}, "dirs": ["h", "src/VERSION"]}),
        vec![plain()],
    ));
    s.push((
        "update_a_marker_directory_is_no_marker",
        json!({"files": {"src/VERSION": "155"}, "dirs": ["h/state/installed-version"]}),
        vec![dry()],
    ));
    s.push((
        "update_that_would_stamp_the_marker_is_python_s",
        tree(Some("155\n"), Some("154 abc\n")),
        vec![json!({"cmd": "update", "home": "@/h", "source": "@/src", "declines": true})],
    ));
    s.push((
        "update_a_control_separator_is_declined",
        tree(Some("155\u{1f}\n"), Some("155")),
        vec![json!({"cmd": "update", "home": "@/h", "source": "@/src", "declines": true})],
    ));
    s.push((
        "update_a_marker_that_is_not_utf8_is_raised_on",
        json!({"files": {"src/VERSION": "155", "h/state/installed-version": {"hex": "ff31353520"}}, "dirs": []}),
        vec![dry()],
    ));
    s.push((
        "repair_with_an_authority",
        json!({"files": {"h/state/studio.db": "x"}, "dirs": []}),
        vec![step("repair", json!({}))],
    ));
    s.push((
        "repair_without_an_authority",
        json!({"files": {}, "dirs": ["h/state"]}),
        vec![step("repair", json!({}))],
    ));
    s.push((
        "repair_a_home_that_does_not_exist",
        json!({"files": {}, "dirs": []}),
        vec![step("repair", json!({"home": "@/nowhere"}))],
    ));
    s.push((
        "repair_an_authority_that_is_not_a_database_or_a_file",
        json!({"files": {}, "dirs": ["h/state/studio.db"]}),
        vec![step("repair", json!({}))],
    ));
    s
}

#[test]
fn every_scenario_matches_the_python_reference() {
    for (name, tree, steps) in scenarios() {
        let inputs = json!({"tree": tree, "steps": steps});
        let want = golden(
            env!("CARGO_MANIFEST_DIR"),
            &format!("runtime_{name}"),
            &inputs,
            |py| {
                let dir = tempfile::tempdir().unwrap();
                let root = root_of(&dir);
                build(&root, &tree);
                let out = py.run(
                    REFERENCE,
                    &[
                        root.to_str().unwrap(),
                        &serde_json::to_string(&steps).unwrap(),
                    ],
                );
                // The marker text can only be compared as written, so keep it; the path is not
                // in it. A reference that raised is recorded by the script as a missing entry.
                serde_json::from_str(&out).expect("the reference prints JSON")
            },
        );
        let want = want.as_array().unwrap();

        let dir = tempfile::tempdir().unwrap();
        let root = root_of(&dir);
        build(&root, &tree);
        let before = marker(&root);
        for (i, wanted) in want.iter().enumerate() {
            let s = &steps[i];
            let home = at(&root, s["home"].as_str().unwrap());
            let source = s.get("source").map(|p| at(&root, p.as_str().unwrap()));
            let dry_run = s.get("dry_run").and_then(Value::as_bool).unwrap_or(false);
            let got: Result<(Value, u8), Declined> = if s["cmd"] == "update" {
                update(
                    &fs::canonicalize(source.unwrap()).unwrap_or_default(),
                    &home,
                    dry_run,
                    &root,
                )
                .map(|u| (u.doc, u.code))
            } else {
                repair_plan(&home, &root).map(|d| (d, 0))
            };
            if wanted.get("raised").is_some() || s.get("declines").is_some() {
                assert!(got.is_err(), "{name} step {i}: the port answered {got:?}");
                assert_eq!(
                    marker(&root),
                    before,
                    "{name} step {i}: wrote before declining"
                );
                continue;
            }
            let (doc, code) = got.unwrap_or_else(|e| panic!("{name} step {i}: declined {e:?}"));
            assert_eq!(
                format!("{}\n", dumps_sorted(&doc)),
                wanted["stdout"].as_str().unwrap().replace("\r\n", "\n"),
                "{name} step {i}: stdout"
            );
            assert_eq!(json!(code), wanted["code"], "{name} step {i}: exit code");
            assert_eq!(
                wanted["marker"], before,
                "{name} step {i}: Python wrote the marker where the port does not"
            );
            assert_eq!(marker(&root), before, "{name} step {i}: the port wrote");
        }
    }
}
