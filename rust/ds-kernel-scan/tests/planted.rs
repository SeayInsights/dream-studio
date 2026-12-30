//! Every planted source of `planted.txt` through the library, one verdict per file.
//!
//! The same table is run through the `ds-kernel-scan` binary by
//! `tests/unit/test_kernel_dependency_policy.py`; a case the scan gets wrong fails in both.

use std::collections::{BTreeMap, BTreeSet, HashMap};

use ds_kernel_scan::{scan_sources, FileReport, Options};

const TABLE: &str = include_str!("planted.txt");

#[derive(Default)]
struct Expect {
    caps: BTreeSet<String>,
    crates: Option<BTreeSet<String>>,
    refuse: Vec<String>,
    excluded: bool,
}

#[derive(Default)]
struct Case {
    name: String,
    externs: Option<String>,
    /// Files under `src/` that are roots of their own (a build script kept in `src/`).
    roots: Vec<String>,
    files: BTreeMap<String, String>,
    expect: BTreeMap<String, Expect>,
}

fn words(value: &str) -> BTreeSet<String> {
    value.split_whitespace().map(str::to_string).collect()
}

enum Block {
    None,
    Source(String),
    Expect(String),
}

fn parse(table: &str) -> Vec<Case> {
    let mut cases: Vec<Case> = Vec::new();
    let mut block = Block::None;
    for line in table.lines() {
        if line == "#" || line.starts_with("# ") {
            continue;
        }
        if let Some(name) = line.strip_prefix("## ") {
            cases.push(Case {
                name: name.trim().to_string(),
                ..Case::default()
            });
            block = Block::None;
            continue;
        }
        let Some(case) = cases.last_mut() else {
            continue;
        };
        if let Some(rest) = line.strip_prefix("### expect") {
            let path = rest.trim();
            let path = if path.is_empty() { "src/lib.rs" } else { path };
            case.expect.entry(path.to_string()).or_default();
            block = Block::Expect(path.to_string());
            continue;
        }
        if let Some(path) = line.strip_prefix("### ") {
            case.files.insert(path.trim().to_string(), String::new());
            block = Block::Source(path.trim().to_string());
            continue;
        }
        match &block {
            Block::None => {
                if let Some(value) = line.strip_prefix("externs:") {
                    case.externs = Some(value.trim().to_string());
                }
                if let Some(value) = line.strip_prefix("roots:") {
                    case.roots = value.split_whitespace().map(str::to_string).collect();
                }
            }
            Block::Source(path) => {
                let text = case
                    .files
                    .get_mut(path)
                    .expect("a source block has its file");
                text.push_str(line);
                text.push('\n');
            }
            Block::Expect(path) => {
                if line.trim().is_empty() {
                    continue;
                }
                let want = case
                    .expect
                    .get_mut(path)
                    .expect("an expect block has its entry");
                let (key, value) = line
                    .split_once(':')
                    .expect("an expectation is `key: value`");
                let value = value.trim();
                match key.trim() {
                    "caps" => want.caps = words(value),
                    "crates" => want.crates = Some(words(value)),
                    "refuse" => want.refuse.push(value.to_string()),
                    "excluded" => want.excluded = value == "yes",
                    other => panic!("{}: unknown expectation `{other}`", case.name),
                }
            }
        }
    }
    cases
}

const DEFAULT_EXTERNS: &str = "sha2 libc windows_sys serde_json thiserror evil";

fn externs(spec: &str) -> HashMap<String, String> {
    spec.split_whitespace()
        .map(|entry| match entry.split_once('=') {
            Some((name, real)) => (name.to_string(), real.to_string()),
            None => (entry.to_string(), entry.to_string()),
        })
        .collect()
}

fn run(case: &Case) -> BTreeMap<String, FileReport> {
    let mut files = case.files.clone();
    files.entry("src/lib.rs".to_string()).or_default();
    let roots: Vec<String> = files
        .keys()
        .filter(|p| !p.starts_with("src/") || case.roots.contains(p))
        .cloned()
        .collect();
    let options = Options {
        externs: externs(case.externs.as_deref().unwrap_or(DEFAULT_EXTERNS)),
        roots,
    };
    scan_sources(&files, &options)
}

/// What is wrong with one file's verdict, or nothing.
fn check(path: &str, want: &Expect, got: &FileReport) -> Vec<String> {
    let mut wrong = Vec::new();
    let caps: BTreeSet<String> = got.capabilities.iter().map(|c| c.to_string()).collect();
    if caps != want.caps {
        wrong.push(format!(
            "{path}: capabilities {caps:?}, wanted {:?}",
            want.caps
        ));
    }
    if let Some(crates) = &want.crates {
        if &got.crates != crates {
            wrong.push(format!(
                "{path}: crates {:?}, wanted {crates:?}",
                got.crates
            ));
        }
    }
    if got.excluded != want.excluded {
        wrong.push(format!(
            "{path}: excluded {}, wanted {}",
            got.excluded, want.excluded
        ));
    }
    let mut unmatched: Vec<&String> = got.refusals.iter().collect();
    for text in &want.refuse {
        match unmatched.iter().position(|r| r.contains(text.as_str())) {
            Some(at) => {
                unmatched.remove(at);
            }
            None => wrong.push(format!(
                "{path}: no refusal contains `{text}`; refusals: {:?}",
                got.refusals
            )),
        }
    }
    for extra in unmatched {
        wrong.push(format!("{path}: unexpected refusal: {extra}"));
    }
    wrong
}

#[test]
fn the_table_is_well_formed() {
    let cases = parse(TABLE);
    assert!(cases.len() > 400, "the table has {} cases", cases.len());
    let names: BTreeSet<&str> = cases.iter().map(|c| c.name.as_str()).collect();
    assert_eq!(names.len(), cases.len(), "two cases have the same name");
    for case in &cases {
        assert!(
            !case.files.is_empty() || !case.expect.is_empty(),
            "{}: empty",
            case.name
        );
        for path in case.expect.keys() {
            assert!(
                case.files.contains_key(path) || path == "src/lib.rs",
                "{}: expects {path}, which the case does not have",
                case.name
            );
        }
    }
}

#[test]
fn planted_cases() {
    let mut failures = Vec::new();
    for case in parse(TABLE) {
        let reports = run(&case);
        for (path, want) in &case.expect {
            match reports.get(path) {
                Some(got) => failures.extend(
                    check(path, want, got)
                        .into_iter()
                        .map(|w| format!("[{}] {w}", case.name)),
                ),
                None => failures.push(format!("[{}] {path} was not scanned", case.name)),
            }
        }
    }
    assert!(
        failures.is_empty(),
        "{} wrong verdict(s):\n{}",
        failures.len(),
        failures.join("\n")
    );
}

fn chain(length: usize) -> BTreeMap<String, String> {
    let mut text = String::from("use std as a0;\n");
    for i in 1..length {
        text.push_str(&format!("use a{} as a{i};\n", i - 1));
    }
    text.push_str(&format!("fn f() {{ a{}::fs::read(p); }}\n", length - 1));
    BTreeMap::from([("src/lib.rs".to_string(), text)])
}

#[test]
fn a_chain_of_imports_is_followed_and_one_too_long_is_a_refusal_not_a_crash() {
    let options = Options::default();
    let short = &scan_sources(&chain(50), &options)["src/lib.rs"];
    assert!(short.capabilities.contains("fs") && short.refusals.is_empty());
    let long = &scan_sources(&chain(3000), &options)["src/lib.rs"];
    assert!(
        long.refusals.iter().any(|r| r.contains("step limit")),
        "{:?}",
        long.refusals
    );
}
