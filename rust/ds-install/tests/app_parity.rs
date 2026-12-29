//! Parity between the activation step of `ds self-install` (`core/self_install.py` `_activate`)
//! and `ds_install::app::activate`.
//!
//! Each scenario is a tree (directories, files, and links made with the port's own `make_link`)
//! and a list of steps. Python runs them (`tools/app_reference.py`, recorded into
//! `tests/golden/app_*.json` by `rust/tools/regen-golden.sh`) and the port runs them on a copy of
//! the same tree. Compared after every step: the whole tree under the home (directories, file
//! contents, where each link points), and whether the step raised. Where Python raises, the port
//! must fail with the tree left exactly as Python leaves it.

mod common;

use std::fs;
use std::path::Path;

use common::{build, root_of};
use ds_golden::golden;
use ds_install::app::{activate, make_link, read_current};
use serde_json::{json, Map, Value};

const REFERENCE: &str = include_str!("../tools/app_reference.py");

const A: &str = "155-aaaaaaaaaa";
const B: &str = "156-bbbbbbbbbb";
const C: &str = "157-cccccccccc";

type Scenario = (&'static str, Value, Vec<Value>);

fn app(id: &str) -> String {
    format!("h/app/{id}/ds-rs")
}

/// A tree with the given apps, `links` as `name -> app id` under `h/app`, and extra files.
fn tree(apps: &[&str], links: &[(&str, &str)], files: &[(&str, &str)]) -> Value {
    let mut f = Map::new();
    for id in apps {
        f.insert(app(id), json!("binary"));
    }
    for (name, text) in files {
        f.insert((*name).into(), json!(text));
    }
    let links: Map<String, Value> = links.iter().map(|(n, t)| ((*n).into(), json!(t))).collect();
    json!({"files": f, "dirs": ["h"], "links": links})
}

fn install(id: &str, version: &str) -> Value {
    json!({"fn": "activate", "app_id": id, "version": version, "sha": format!("{}{}", id.rsplit('-').next().unwrap(), "0123456789abcdef0123456789abcdef")})
}

fn scenarios() -> Vec<Scenario> {
    let read = || json!({"fn": "read_current"});
    vec![
        (
            "a_first_install",
            tree(&[A], &[], &[]),
            vec![read(), install(A, "155"), read()],
        ),
        (
            "an_update_records_the_previous_app",
            tree(
                &[A, B],
                &[("current", A)],
                &[("h/state/installed-version", "155 old\n")],
            ),
            vec![read(), install(B, "156"), read()],
        ),
        (
            "reinstalling_the_live_app_keeps_previous",
            tree(
                &[A, B],
                &[("current", A)],
                &[("h/app/previous", "154-zzzzzzzzzz\n")],
            ),
            vec![install(A, "155")],
        ),
        (
            "an_update_then_another_then_a_return",
            tree(&[A, B, C], &[("current", A)], &[]),
            vec![install(B, "156"), install(C, "157"), install(A, "155")],
        ),
        (
            "a_stale_staged_link_from_a_crash_is_replaced",
            tree(&[A, B, C], &[("current", A), ("current.new", C)], &[]),
            vec![install(B, "156")],
        ),
        (
            "current_is_a_real_directory_so_nothing_is_replaced",
            json!({"files": {"h/app/current/keep": "x", "h/app/155-aaaaaaaaaa/ds-rs": "b", "h/app/156-bbbbbbbbbb/ds-rs": "b"}, "dirs": [], "links": {}}),
            vec![install(B, "156")],
        ),
        (
            "current_is_an_empty_directory",
            json!({"files": {"h/app/155-aaaaaaaaaa/ds-rs": "b", "h/app/156-bbbbbbbbbb/ds-rs": "b"}, "dirs": ["h/app/current"], "links": {}}),
            vec![install(B, "156")],
        ),
        (
            "a_dangling_current_is_replaced",
            {
                // The app `current` names is removed after the link is made.
                let mut t = tree(&[A, B], &[("current", A)], &[]);
                t["remove"] = json!(["h/app/155-aaaaaaaaaa"]);
                t
            },
            vec![install(B, "156"), read()],
        ),
        (
            "state_is_created_and_the_marker_overwritten",
            tree(&[A], &[], &[]),
            vec![install(A, "155"), install(A, "155")],
        ),
    ]
}

fn make_links(root: &Path, tree: &Value) {
    for (name, target) in tree["links"].as_object().into_iter().flatten() {
        make_link(
            &root.join("h/app").join(name),
            &root.join("h/app").join(target.as_str().unwrap()),
        )
        .unwrap();
    }
    for dir in tree["remove"].as_array().into_iter().flatten() {
        fs::remove_dir_all(root.join(dir.as_str().unwrap())).unwrap();
    }
}

/// What the reference's `tree()` lists: everything under `h` but `bin`.
fn dump(root: &Path) -> Value {
    fn walk(base: &Path, dir: &Path, out: &mut Map<String, Value>) {
        let mut entries: Vec<_> = fs::read_dir(dir).unwrap().map(|e| e.unwrap()).collect();
        entries.sort_by_key(|e| e.file_name());
        for entry in entries {
            let path = entry.path();
            let rel = path
                .strip_prefix(base)
                .unwrap()
                .to_string_lossy()
                .replace('\\', "/");
            if rel == "bin" {
                continue;
            }
            let meta = fs::symlink_metadata(&path).unwrap();
            if meta.file_type().is_symlink() {
                let target = fs::read_link(&path).unwrap();
                let name = target.file_name().unwrap().to_string_lossy().into_owned();
                out.insert(rel, json!({"link": name}));
            } else if meta.is_dir() {
                out.insert(rel, json!("dir"));
                walk(base, &path, out);
            } else {
                let text = String::from_utf8_lossy(&fs::read(&path).unwrap()).replace("\r\n", "\n");
                out.insert(rel, json!({"file": text}));
            }
        }
    }
    let home = root.join("h");
    let mut out = Map::new();
    walk(&home, &home, &mut out);
    Value::Object(out)
}

fn crlf_iff_windows(root: &Path, name: &str) {
    let path = root.join("h").join(name);
    if let Ok(bytes) = fs::read(&path) {
        assert_eq!(
            bytes.windows(2).any(|w| w == b"\r\n"),
            cfg!(windows),
            "{name}: line ends"
        );
    }
}

#[test]
fn every_scenario_matches_the_python_reference() {
    for (name, tree, steps) in scenarios() {
        let inputs = json!({"tree": tree, "steps": steps});
        let want = golden(
            env!("CARGO_MANIFEST_DIR"),
            &format!("app_{name}"),
            &inputs,
            |py| {
                let dir = tempfile::tempdir().unwrap();
                let root = root_of(&dir);
                build(&root, &tree);
                make_links(&root, &tree);
                let out = py.run(
                    REFERENCE,
                    &[
                        root.to_str().unwrap(),
                        &serde_json::to_string(&steps).unwrap(),
                    ],
                );
                serde_json::from_str(&out).expect("the reference prints JSON")
            },
        );
        let want = want.as_array().unwrap();
        assert_eq!(want.len(), steps.len(), "{name}: one answer per step");

        let dir = tempfile::tempdir().unwrap();
        let root = root_of(&dir);
        build(&root, &tree);
        make_links(&root, &tree);
        let home = root.join("h");
        for (i, wanted) in want.iter().enumerate() {
            let step = &steps[i];
            let current = read_current(&home.join("app"));
            if step["fn"] == "read_current" {
                assert_eq!(json!(current), wanted["value"], "{name} step {i}: current");
            } else {
                let got = activate(
                    &home,
                    step["app_id"].as_str().unwrap(),
                    step["version"].as_str().unwrap(),
                    step["sha"].as_str().unwrap(),
                    current.as_deref(),
                );
                assert_eq!(
                    got.is_err(),
                    wanted.get("raised").is_some(),
                    "{name} step {i}: {got:?} against {wanted}"
                );
                if got.is_ok() {
                    crlf_iff_windows(&root, "state/installed-version");
                }
            }
            assert_eq!(dump(&root), wanted["tree"], "{name} step {i}: the tree");
        }
    }
}
