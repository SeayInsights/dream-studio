//! Parity between `core/installed_productization_backup.py` (`ds backup`, `restore-check`,
//! `restore`) and `ds_install`.
//!
//! Each scenario is a directory tree and a list of steps. Python runs the steps on one copy of the
//! tree (`tools/backup_reference.py`, with `datetime.now` pinned; recorded into
//! `tests/golden/parity.json` by `rust/tools/regen-golden.sh`), and the port runs them on another.
//! What is compared is every document returned, with the root of the tree and the path
//! separator normalised, and the whole tree left behind: each path, its size, its modification
//! time and its content (a JSON file as a value, so a manifest is compared field by field).
//!
//! Where Python raises, the port must decline or fail instead, and must have written nothing.

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

use ds_golden::{assert_same, golden};
use ds_install::backup::LATEST_MIGRATION_VERSION;
use ds_install::{
    backup_runtime, restore_runtime, restore_runtime_check, Clock, Declined, Unanswered,
};
use serde_json::{json, Map, Value};

const REFERENCE: &str = include_str!("../tools/backup_reference.py");
const MTIME: u64 = 1_700_000_000;
const NOW: [i64; 2] = [1_798_461_296, 789]; // 2026-12-28T12:34:56.000789Z

fn root_of(dir: &tempfile::TempDir) -> PathBuf {
    let canonical = fs::canonicalize(dir.path()).unwrap();
    let text = canonical.to_string_lossy();
    PathBuf::from(text.strip_prefix(r"\\?\").unwrap_or(&text).to_string())
}

/// Create the scenario's files (`tree.files`, name -> text) and directories (`tree.dirs`), each
/// file with its own modification time so a copy that does not carry it shows.
fn build(root: &Path, tree: &Value) {
    for dir in tree["dirs"].as_array().into_iter().flatten() {
        fs::create_dir_all(root.join(dir.as_str().unwrap())).unwrap();
    }
    for (n, (name, text)) in tree["files"].as_object().into_iter().flatten().enumerate() {
        let path = root.join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, text.as_str().unwrap()).unwrap();
        let when = std::time::UNIX_EPOCH + std::time::Duration::from_secs(MTIME + 7 * n as u64);
        fs::File::options()
            .write(true)
            .open(&path)
            .unwrap()
            .set_modified(when)
            .unwrap();
    }
}

fn norm_text(text: &str, root: &Path) -> String {
    text.replace(&*root.to_string_lossy(), "<ROOT>")
        .replace('\\', "/")
}

/// A file's text as every platform writes it: `\n` line ends, `<ROOT>` for the temporary
/// directory, `/` for a path separator (JSON escapes a Windows `\` as `\\`).
fn norm_file_text(text: &str, root: &Path) -> String {
    let root = root.to_string_lossy();
    text.replace("\r\n", "\n")
        .replace(&*root.replace('\\', "\\\\"), "<ROOT>")
        .replace(&*root, "<ROOT>")
        .replace("\\\\", "/")
}

fn norm(value: &Value, root: &Path) -> Value {
    match value {
        Value::String(s) => Value::String(norm_text(s, root)),
        Value::Array(a) => Value::Array(a.iter().map(|v| norm(v, root)).collect()),
        Value::Object(o) => Value::Object(
            o.iter()
                .map(|(k, v)| {
                    // The manifest's schema version is the newest migration shipped: a number
                    // that changes with every migration, so it is compared as "the newest".
                    if k == "schema_version" && *v == json!(LATEST_MIGRATION_VERSION) {
                        return (k.clone(), json!("<newest migration>"));
                    }
                    (k.clone(), norm(v, root))
                })
                .collect::<Map<_, _>>(),
        ),
        other => other.clone(),
    }
}

fn dump(root: &Path) -> Value {
    fn walk(dir: &Path, root: &Path, out: &mut BTreeMap<String, Value>) {
        let mut entries: Vec<_> = fs::read_dir(dir)
            .unwrap()
            .map(|e| e.unwrap().path())
            .collect();
        entries.sort();
        for path in entries {
            let rel = path
                .strip_prefix(root)
                .unwrap()
                .to_string_lossy()
                .replace('\\', "/");
            let meta = fs::metadata(&path).unwrap();
            if meta.is_dir() {
                out.insert(rel, json!({"kind": "dir"}));
                walk(&path, root, out);
            } else {
                let mut bytes = fs::read(&path).unwrap();
                let secs = meta
                    .modified()
                    .unwrap()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap()
                    .as_secs();
                // A file the scenario made keeps its own time through a copy; one the command
                // wrote has the time it was written, which no two runs share.
                let written = !(MTIME..MTIME + 1000).contains(&secs);
                let content = match serde_json::from_slice::<Value>(&bytes) {
                    Ok(v) if v.is_object() => {
                        if written {
                            // Python wrote it as text: `\r\n` on Windows and only there.
                            assert_eq!(bytes.contains(&b'\r'), cfg!(windows), "{rel}");
                        }
                        // The size is of the text with the platform and the temporary
                        // directory taken out (line ends, the root's spelling in the JSON
                        // escaping, separators), so it is the same on every machine yet still
                        // moves with any other byte: indentation, key order, a field.
                        bytes =
                            norm_file_text(&String::from_utf8(bytes).unwrap(), root).into_bytes();
                        norm(&v, root)
                    }
                    _ => json!(String::from_utf8_lossy(&bytes)),
                };
                let mtime = if written {
                    json!("written now")
                } else {
                    json!(secs)
                };
                out.insert(
                    rel,
                    json!({"kind": "file", "size": bytes.len(), "mtime": mtime, "content": content}),
                );
            }
        }
    }
    let mut out = BTreeMap::new();
    walk(root, root, &mut out);
    json!(out)
}

fn path_arg(step: &Value, key: &str, root: &Path) -> Option<String> {
    step.get(key)
        .and_then(Value::as_str)
        .map(|text| match text.strip_prefix('@') {
            Some(rest) => format!("{}{}", root.display(), rest),
            None => text.to_string(),
        })
}

/// One step through the port: a document, or why it is not one.
fn run_step(step: &Value, root: &Path) -> Result<Value, Unanswered> {
    let now = step
        .get("now")
        .and_then(Value::as_array)
        .map(|n| Clock {
            secs: n[0].as_i64().unwrap(),
            micros: n[1].as_i64().unwrap() as u32,
        })
        .unwrap_or(Clock { secs: 0, micros: 0 });
    let home = path_arg(step, "home", root).unwrap();
    let home = Path::new(&home);
    let backup_dir = path_arg(step, "backup_dir", root);
    let execute = step
        .get("execute")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    match step["cmd"].as_str().unwrap() {
        "backup" => backup_runtime(home, backup_dir.as_deref(), execute, root, now),
        "restore-check" => {
            let backup = path_arg(step, "backup_path", root).unwrap();
            restore_runtime_check(home, Path::new(&backup), root).map_err(Unanswered::from)
        }
        _ => {
            let backup = path_arg(step, "backup_path", root).unwrap();
            let force = step.get("force").and_then(Value::as_bool).unwrap_or(false);
            restore_runtime(
                home,
                Path::new(&backup),
                backup_dir.as_deref(),
                execute,
                force,
                root,
                now,
            )
        }
    }
}

fn step(cmd: &str, extra: Value) -> Value {
    let mut base = json!({"cmd": cmd, "home": "@/h", "now": NOW});
    for (k, v) in extra.as_object().unwrap() {
        base[k] = v.clone();
    }
    base
}

fn live() -> Value {
    json!({"h/state/studio.db": "AUTHORITY-v1", "h/state/files.db": "FILES-v1"})
}

fn a_backup(name: &str, files: &[&str]) -> Map<String, Value> {
    let mut m = Map::new();
    for f in files {
        let text = match *f {
            "backup-manifest.json" => "{\"backup_id\": \"x\"}".to_string(),
            other => format!("{other}-from-{name}"),
        };
        m.insert(format!("{name}/{f}"), json!(text));
    }
    m
}

fn files(parts: Vec<Value>) -> Value {
    let mut all = Map::new();
    for part in parts {
        for (k, v) in part.as_object().unwrap() {
            all.insert(k.clone(), v.clone());
        }
    }
    json!({"files": all, "dirs": []})
}

fn scenarios() -> Vec<(&'static str, Value, Vec<Value>)> {
    let ready = || {
        Value::Object(a_backup(
            "b",
            &["studio.db", "files.db", "backup-manifest.json"],
        ))
    };
    let mut s: Vec<(&'static str, Value, Vec<Value>)> = vec![];

    s.push((
        "backup_plan_default",
        files(vec![live()]),
        vec![step("backup", json!({}))],
    ));
    s.push((
        "backup_plan_without_an_authority",
        json!({"files": {}, "dirs": ["h"]}),
        vec![step("backup", json!({}))],
    ));
    s.push((
        "backup_execute_default",
        files(vec![live()]),
        vec![step("backup", json!({"execute": true}))],
    ));
    s.push((
        "backup_execute_without_an_authority",
        json!({"files": {}, "dirs": ["h/state"]}),
        vec![step("backup", json!({"execute": true}))],
    ));
    s.push((
        "backup_execute_to_an_absolute_dir",
        files(vec![live()]),
        vec![step(
            "backup",
            json!({"execute": true, "backup_dir": "@/out/here"}),
        )],
    ));
    s.push((
        "backup_execute_to_a_relative_dir",
        files(vec![live()]),
        vec![step(
            "backup",
            json!({"execute": true, "backup_dir": "rel/dir"}),
        )],
    ));
    s.push((
        "backup_an_empty_dir_argument_is_the_default",
        files(vec![live()]),
        vec![step("backup", json!({"execute": true, "backup_dir": ""}))],
    ));
    s.push((
        "backup_twice_in_one_second_overwrites",
        files(vec![live()]),
        vec![
            step("backup", json!({"execute": true})),
            step("backup", json!({"execute": true})),
        ],
    ));
    s.push((
        "backup_unicode_home",
        json!({"files": {"h\u{e9}\u{1f600}/state/studio.db": "A"}, "dirs": []}),
        vec![
            step("backup", json!({"home": "@/h\u{e9}\u{1f600}"})),
            step(
                "backup",
                json!({"home": "@/h\u{e9}\u{1f600}", "execute": true}),
            ),
        ],
    ));
    s.push((
        "backup_plan_with_the_authority_a_directory",
        json!({"files": {}, "dirs": ["h/state/studio.db"]}),
        vec![step("backup", json!({}))],
    ));
    s.push((
        "backup_execute_with_the_authority_a_directory_is_raised_on",
        json!({"files": {}, "dirs": ["h/state/studio.db"]}),
        vec![step("backup", json!({"execute": true}))],
    ));

    s.push((
        "restore_check_every_state_of_a_backup",
        files(vec![
            live(),
            ready(),
            Value::Object(a_backup("nomanifest", &["studio.db"])),
            Value::Object(a_backup("nodb", &["backup-manifest.json", "files.db"])),
        ]),
        vec![
            step("restore-check", json!({"backup_path": "@/b"})),
            step("restore-check", json!({"backup_path": "@/nomanifest"})),
            step("restore-check", json!({"backup_path": "@/nodb"})),
            step("restore-check", json!({"backup_path": "@/missing"})),
            step("restore-check", json!({"backup_path": "b"})),
            step("restore-check", json!({"backup_path": "@/x/y/../../b"})),
            step(
                "restore-check",
                json!({"backup_path": "@/b/./studio.db/.."}),
            ),
        ],
    ));
    s.push((
        "restore_dry_run_refusal_and_force_plan",
        files(vec![
            live(),
            ready(),
            Value::Object(a_backup("nodb", &["files.db"])),
        ]),
        vec![
            step("restore", json!({"backup_path": "@/b"})),
            step("restore", json!({"backup_path": "@/missing"})),
            step(
                "restore",
                json!({"backup_path": "@/missing", "force": true}),
            ),
            step("restore", json!({"backup_path": "@/nodb", "force": true})),
            step("restore", json!({"backup_path": "@/nodb", "execute": true})),
        ],
    ));
    s.push((
        "restore_execute_replaces_both_databases_and_clears_sidecars",
        files(vec![
            live(),
            json!({"h/state/studio.db-wal": "WAL", "h/state/studio.db-shm": "SHM",
                   "h/state/files.db-wal": "WAL2"}),
            ready(),
        ]),
        vec![step(
            "restore",
            json!({"backup_path": "@/b", "execute": true}),
        )],
    ));
    s.push((
        "restore_execute_with_a_chosen_pre_restore_dir",
        files(vec![live(), ready()]),
        vec![step(
            "restore",
            json!({"backup_path": "@/b", "execute": true, "backup_dir": "@/safe"}),
        )],
    ));
    s.push((
        "restore_execute_forced_with_only_files_db",
        files(vec![live(), Value::Object(a_backup("only", &["files.db"]))]),
        vec![step(
            "restore",
            json!({"backup_path": "@/only", "execute": true, "force": true}),
        )],
    ));
    s.push((
        "restore_execute_into_a_home_with_no_state_directory",
        json!({"files": ready(), "dirs": ["h"]}),
        vec![step(
            "restore",
            json!({"backup_path": "@/b", "execute": true}),
        )],
    ));
    s.push((
        "restore_execute_forced_from_nothing_changes_only_the_pre_restore_backup",
        files(vec![live()]),
        vec![step(
            "restore",
            json!({"backup_path": "@/missing", "execute": true, "force": true}),
        )],
    ));
    s.push((
        "restore_execute_with_a_sidecar_directory_is_raised_on",
        json!({"files": files(vec![live(), ready()])["files"], "dirs": ["h/state/studio.db-wal"]}),
        vec![step(
            "restore",
            json!({"backup_path": "@/b", "execute": true}),
        )],
    ));
    s.push((
        "restore_execute_from_the_live_state_is_raised_on",
        files(vec![live()]),
        vec![step(
            "restore",
            json!({"backup_path": "@/h/state", "execute": true}),
        )],
    ));
    s.push((
        "backup_then_check_then_restore_what_it_wrote",
        files(vec![live()]),
        vec![
            step("backup", json!({"execute": true})),
            step(
                "restore-check",
                json!({"backup_path": "@/h/backups/backup-20261228T123456Z"}),
            ),
            step(
                "restore",
                json!({"backup_path": "@/h/backups/backup-20261228T123456Z", "execute": true,
                       "now": [1_798_461_300, 5]}),
            ),
        ],
    ));
    s
}

#[test]
fn every_scenario_matches_the_python_reference() {
    for (name, tree, steps) in scenarios() {
        let inputs = json!({"tree": tree, "steps": steps});
        let want = golden(env!("CARGO_MANIFEST_DIR"), name, &inputs, |py| {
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
            let docs: Vec<Value> = serde_json::from_str::<Vec<Value>>(&out)
                .expect("the reference prints JSON")
                .iter()
                .map(|d| norm(d, &root))
                .collect();
            json!({"docs": docs, "tree": dump(&root)})
        });

        let dir = tempfile::tempdir().unwrap();
        let root = root_of(&dir);
        build(&root, &tree);
        let docs = want["docs"].as_array().unwrap();
        let mut raised = false;
        for (i, wanted) in docs.iter().enumerate() {
            let before = dump(&root);
            let got = run_step(&steps[i], &root);
            if let Some(class) = wanted.get("raised") {
                assert!(
                    matches!(got, Err(Unanswered::Declined(Declined(_)))),
                    "{name} step {i}: Python raised {class}, the port answered {got:?}"
                );
                assert_eq!(
                    dump(&root),
                    before,
                    "{name} step {i}: the port wrote before declining"
                );
                raised = true;
                break;
            }
            let doc = got.unwrap_or_else(|e| panic!("{name} step {i}: not answered: {e:?}"));
            assert_same(
                &norm(&doc, &root),
                &wanted["doc"],
                &format!("{name} step {i}"),
            );
        }
        if !raised {
            assert_same(
                &dump(&root),
                &want["tree"],
                &format!("{name}: the tree left behind"),
            );
        }
    }
}
