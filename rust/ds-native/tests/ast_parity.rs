//! The Python side of `ds_native::ast` against `core/verified_runs/pyfunctions.py`, over every
//! Python file this repository tracks outside `tests/`.
//!
//! Two things are compared. The functions found must be the same: qualified name, first and last
//! line, parameters. And the functions the two call "the same function" (equal normalised
//! fingerprint) must be the same groups. The hashes themselves cannot match: one is over Python's
//! `ast`, the other over tree-sitter's tree.
//!
//! Skipped, with a message, when no Python 3.11+ that can import `core` is found (`DS_PYTHON`).

mod common;

use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};

use ds_native::ast::{extract_functions, Lang};
use serde_json::Value;

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .expect("repo root")
}

fn python() -> Option<String> {
    let candidates = common::hermetic::input("DS_PYTHON")
        .into_iter()
        .chain(["python3", "python", "py"].map(String::from));
    candidates.into_iter().find(|exe| {
        common::hermetic::command(exe)
            .args([
                "-c",
                "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)",
            ])
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
    })
}

const PY: &str = r#"
import json, sys
from pathlib import Path
from core.verified_runs.pyfunctions import UNREADABLE_SOURCE, extract_functions, read_source

out = {}
for rel in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    try:
        text, _ = read_source(Path(rel))
        fns = extract_functions(text, rel)
    except UNREADABLE_SOURCE:
        out[rel] = None
        continue
    out[rel] = [
        {"q": q, "start": f.lineno, "end": f.end_lineno, "params": list(f.params),
         "fp": f.fingerprint}
        for q, f in fns.items()
    ]
print(json.dumps(out))
"#;

fn tracked_python_files(root: &Path) -> Vec<String> {
    let out = common::hermetic::command("git")
        .current_dir(root)
        .args(["ls-files", "-z", "--", "*.py"])
        .output()
        .expect("git runs");
    String::from_utf8_lossy(&out.stdout)
        .split('\0')
        .filter(|p| !p.is_empty() && !p.starts_with("tests/") && !p.starts_with(".dream-command"))
        .map(String::from)
        .collect()
}

/// `Path.read_text` as `pyfunctions.read_source` does it, for files that are plain UTF-8.
fn read(root: &Path, rel: &str) -> Option<String> {
    let bytes = std::fs::read(root.join(rel)).ok()?;
    let text = String::from_utf8(bytes).ok()?;
    let text = text.strip_prefix('\u{feff}').unwrap_or(&text);
    Some(text.replace("\r\n", "\n").replace('\r', "\n"))
}

#[test]
fn python_functions_and_duplicate_groups_match_pyfunctions() {
    let Some(exe) = python() else {
        eprintln!("skipped: no Python >= 3.11 on PATH (set DS_PYTHON)");
        return;
    };
    let root = repo_root();
    let files: Vec<String> = tracked_python_files(&root)
        .into_iter()
        .filter(|f| read(&root, f).is_some())
        .collect();
    let list = tempfile::NamedTempFile::new().unwrap();
    std::fs::write(list.path(), files.join("\n")).unwrap();
    let run = common::hermetic::command(&exe)
        .current_dir(&root)
        .env("PYTHONPATH", &root)
        .env("PYTHONIOENCODING", "utf-8")
        .args(["-c", PY])
        .arg(list.path())
        .output()
        .unwrap();
    if !run.status.success() {
        let err = String::from_utf8_lossy(&run.stderr);
        if err.contains("ModuleNotFoundError") {
            eprintln!("skipped: {exe} cannot import the dream-studio packages: {err}");
            return;
        }
        panic!("python failed: {err}");
    }
    let want: BTreeMap<String, Value> = serde_json::from_slice(&run.stdout).unwrap();

    let mut file_mismatches = Vec::new();
    let mut parse_disagreements = Vec::new();
    let mut py_groups: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut rs_groups: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut total = 0usize;
    for rel in &files {
        let text = read(&root, rel).unwrap();
        let got = extract_functions(Lang::Python, &text, rel);
        let py = &want[rel];
        match (got, py.is_null()) {
            (Ok(_), true) | (Err(_), false) => {
                parse_disagreements.push(rel.clone());
                continue;
            }
            (Err(_), true) => continue,
            (Ok(got), false) => {
                let expect = py.as_array().unwrap();
                let a: Vec<(String, u64, u64, Vec<String>)> = got
                    .iter()
                    .map(|f| {
                        (
                            f.qualname.clone(),
                            f.start_line as u64,
                            f.end_line as u64,
                            f.params.clone(),
                        )
                    })
                    .collect();
                let b: Vec<(String, u64, u64, Vec<String>)> = expect
                    .iter()
                    .map(|f| {
                        (
                            f["q"].as_str().unwrap().to_string(),
                            f["start"].as_u64().unwrap(),
                            f["end"].as_u64().unwrap(),
                            f["params"]
                                .as_array()
                                .unwrap()
                                .iter()
                                .map(|p| p.as_str().unwrap().to_string())
                                .collect(),
                        )
                    })
                    .collect();
                if a != b {
                    let sa: BTreeSet<_> = a.iter().collect();
                    let sb: BTreeSet<_> = b.iter().collect();
                    file_mismatches.push(format!(
                        "{rel}: rust-only {:?} python-only {:?}",
                        sa.difference(&sb).take(3).collect::<Vec<_>>(),
                        sb.difference(&sa).take(3).collect::<Vec<_>>()
                    ));
                }
                total += a.len();
                for (f, e) in got.iter().zip(expect) {
                    let key = format!("{rel}::{}", f.qualname);
                    rs_groups
                        .entry(f.fingerprint.clone())
                        .or_default()
                        .insert(key.clone());
                    py_groups
                        .entry(e["fp"].as_str().unwrap().to_string())
                        .or_default()
                        .insert(key);
                }
            }
        }
    }
    let groups = |m: &BTreeMap<String, BTreeSet<String>>| -> BTreeSet<BTreeSet<String>> {
        m.values().filter(|g| g.len() > 1).cloned().collect()
    };
    let (pg, rg) = (groups(&py_groups), groups(&rs_groups));
    let py_only: Vec<_> = pg.difference(&rg).collect();
    let rs_only: Vec<_> = rg.difference(&pg).collect();

    eprintln!(
        "{} files, {} functions, {} python duplicate groups, {} rust ones",
        files.len(),
        total,
        pg.len(),
        rg.len()
    );
    eprintln!("parse disagreements: {parse_disagreements:?}");
    for m in file_mismatches.iter().take(15) {
        eprintln!("MISMATCH {m}");
    }
    for g in py_only.iter().take(10) {
        eprintln!("PYTHON-ONLY GROUP {g:?}");
    }
    for g in rs_only.iter().take(10) {
        eprintln!("RUST-ONLY GROUP {g:?}");
    }
    assert!(parse_disagreements.is_empty(), "files parsed differently");
    assert!(
        file_mismatches.is_empty(),
        "{} files differ",
        file_mismatches.len()
    );
    assert!(
        py_only.is_empty() && rs_only.is_empty(),
        "duplicate groups differ"
    );
}
