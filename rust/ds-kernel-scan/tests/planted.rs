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
    /// The files the case holds to the shapes of a listed build script.
    build: Vec<String>,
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
                if let Some(value) = line.strip_prefix("build:") {
                    case.build = value.split_whitespace().map(str::to_string).collect();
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
        build_scripts: case.build.clone(),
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

const CFG_TRUTH: &str = include_str!("cfg_truth.txt");

/// Every predicate of `cfg_truth.txt`, in each of its forms, as rustc evaluated it once: the scan
/// keeps exactly the functions the table says and never drops one rustc compiles. A raw `r#true`
/// is not the literal `true`, a raw `r#test` is `test`, and `r#not(..)` is `not(..)`.
#[test]
fn cfg_predicates_are_evaluated_as_rustc_evaluates_them() {
    let mut wrong = Vec::new();
    let mut rows = 0;
    for line in CFG_TRUTH
        .lines()
        .filter(|l| !l.starts_with('#') && !l.is_empty())
    {
        let mut parts = line.splitn(4, ' ');
        let (form, rustc, scan, predicate) = (
            parts.next().unwrap(),
            parts.next().unwrap(),
            parts.next().unwrap(),
            parts.next().unwrap(),
        );
        let attribute = match form {
            "cfg" => format!("#[cfg({predicate})]"),
            "cfg_attr_cfg_test" => format!("#[cfg_attr({predicate}, cfg(test))]"),
            "cfg_attr_test" => format!("#[cfg_attr({predicate}, test)]"),
            other => panic!("unknown form {other}"),
        };
        let source = format!("{attribute} pub fn a() {{ std::process::exit(1) }}\n");
        let files = BTreeMap::from([("src/lib.rs".to_string(), source.clone())]);
        let got = &scan_sources(&files, &Options::default())["src/lib.rs"];
        let kept = got.capabilities.contains("process");
        if rustc == "compiled" && !kept {
            wrong.push(format!("DROPS what rustc compiles: {source}"));
        }
        if kept != (scan == "kept") {
            wrong.push(format!(
                "scan {}, table says {scan}: {source}",
                if kept { "kept" } else { "dropped" }
            ));
        }
        rows += 1;
    }
    assert!(rows > 900, "the table has {rows} rows");
    assert!(
        wrong.is_empty(),
        "{} wrong verdict(s):\n{}",
        wrong.len(),
        wrong.join("\n")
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

const STEP_REFUSAL: &str = "step limit";

/// DEPTH_LIMIT is 200 and the document says a chain "more than 200 long" is refused: the longest
/// chain of imports the scan follows is 199, the one of 200 and every longer one is refused.
#[test]
fn the_depth_limit_is_where_the_document_says() {
    let options = Options::default();
    let ok = &scan_sources(&chain(199), &options)["src/lib.rs"];
    assert!(
        ok.capabilities.contains("fs") && ok.refusals.is_empty(),
        "{ok:?}"
    );
    for length in [200, 201] {
        let got = &scan_sources(&chain(length), &options)["src/lib.rs"];
        assert!(!got.capabilities.contains("fs"), "{length}: {got:?}");
        assert!(
            got.refusals.iter().any(|r| r.contains(STEP_REFUSAL)),
            "{length}: {got:?}"
        );
    }
}

/// `bindings` imports bind the name `x` (the last of them to `std`), and one function uses
/// `x::process::exit`: resolving that use is one step for the path and one for each binding, and only
/// the last binding leads to a capability.
fn many_bindings(bindings: usize) -> BTreeMap<String, String> {
    let mut text = String::new();
    for i in 0..bindings - 1 {
        text.push_str(&format!("use a{i}::x;\n"));
    }
    text.push_str("use std as x;\nfn f() { x::process::exit(1); }\n");
    BTreeMap::from([("src/lib.rs".to_string(), text)])
}

/// STEP_LIMIT is 20,000 steps for one name and the document says "more than 20,000" is refused: a
/// name that takes exactly 20,000 is followed to the last binding, the next one is refused and its
/// last binding is not followed (a `>=` would drop that binding without saying so, one step early).
#[test]
fn the_step_limit_is_where_the_document_says() {
    let options = Options::default();
    let at = &scan_sources(&many_bindings(19_999), &options)["src/lib.rs"];
    assert!(
        at.capabilities.contains("process") && at.refusals.is_empty(),
        "{:?} {:?}",
        at.capabilities,
        at.refusals
    );
    for bindings in [20_000, 20_001] {
        let got = &scan_sources(&many_bindings(bindings), &options)["src/lib.rs"];
        assert!(
            got.refusals.iter().any(|r| r.contains(STEP_REFUSAL)),
            "{bindings}: {:?}",
            got.refusals
        );
        assert!(!got.capabilities.contains("process"), "{bindings}: {got:?}");
    }
}

/// `n` modules nested as files (`src/m0.rs` declares `m1`, and so on) whose innermost function
/// reaches an alias of `std` at the crate root through `n` `super::`.
fn supers(n: usize) -> BTreeMap<String, String> {
    let mut files = BTreeMap::new();
    files.insert(
        "src/lib.rs".to_string(),
        "use std as s;\nmod m0;\n".to_string(),
    );
    let mut dir = String::from("src");
    for i in 0..n {
        let body = if i + 1 < n {
            format!("mod m{};\n", i + 1)
        } else {
            format!("fn f() {{ {}s::fs::read(p); }}\n", "super::".repeat(n))
        };
        files.insert(format!("{dir}/m{i}.rs"), body);
        dir = format!("{dir}/m{i}");
    }
    files
}

/// Each `super::` is a level of nesting, as each import is, and the path and the alias it ends in
/// add three more: a path of 197 is followed and one of 198 is refused.
#[test]
fn a_chain_of_super_is_followed_to_the_depth_limit_and_refused_beyond_it() {
    let options = Options::default();
    let innermost = |n: usize| {
        format!(
            "src/{}m{}.rs",
            (0..n - 1).map(|i| format!("m{i}/")).collect::<String>(),
            n - 1
        )
    };
    let ok = scan_sources(&supers(197), &options);
    let got = &ok[&innermost(197)];
    assert!(
        got.capabilities.contains("fs") && got.refusals.is_empty(),
        "{got:?}"
    );
    for n in [198, 199, 200] {
        let all = scan_sources(&supers(n), &options);
        let got = &all[&innermost(n)];
        assert!(!got.capabilities.contains("fs"), "{n}: {got:?}");
        assert!(
            got.refusals.iter().any(|r| r.contains(STEP_REFUSAL)),
            "{n}: {got:?}"
        );
    }
}

/// A crate whose root declares `modules` module files of their own: `modules + 1` files are read.
fn flat(modules: usize) -> BTreeMap<String, String> {
    let mut files = BTreeMap::new();
    let mut root = String::new();
    for i in 0..modules {
        root.push_str(&format!("mod m{i};\n"));
        files.insert(format!("src/m{i}.rs"), String::new());
    }
    files.insert("src/lib.rs".to_string(), root);
    files
}

/// `outer` `cfg` alternatives of `mod g { mod h; }`, so `src/g/h.rs` is a module of each of them
/// and its own `mod x;` makes `src/g/h/x.rs` one for each of those, and `extra` files besides: the
/// crate is read `2 * outer + 1 + extra` times in all.
fn repeated(outer: usize, extra: usize) -> BTreeMap<String, String> {
    let mut root = String::new();
    for i in 0..outer {
        root.push_str(&format!("#[cfg(p{i})] mod g {{ mod h; }}\n"));
    }
    let mut files = BTreeMap::new();
    for i in 0..extra {
        root.push_str(&format!("mod e{i};\n"));
        files.insert(format!("src/e{i}.rs"), String::new());
    }
    files.insert("src/lib.rs".to_string(), root);
    files.insert("src/g/h.rs".to_string(), "mod x;\n".to_string());
    files.insert(
        "src/g/h/x.rs".to_string(),
        "fn f() { std::fs::read(p); }\n".to_string(),
    );
    files
}

fn limit_refusals(files: &BTreeMap<String, String>) -> BTreeMap<String, BTreeSet<String>> {
    scan_sources(files, &Options::default())
        .into_iter()
        .map(|(path, report)| {
            let limits = report
                .refusals
                .into_iter()
                .filter(|r| r.contains("module files"))
                .collect();
            (path, limits)
        })
        .filter(|(_, limits): &(String, BTreeSet<String>)| !limits.is_empty())
        .collect()
}

/// MODULE_LIMIT is 10,000 reads of module files: 10,000 are read and one more is a refusal, the
/// crate root counted as one of them.
#[test]
fn a_crate_read_10000_times_is_scanned_and_one_read_more_is_refused() {
    assert!(
        limit_refusals(&flat(9_999)).is_empty(),
        "10,000 reads are within the limit"
    );
    let refused = limit_refusals(&flat(10_000));
    assert_eq!(
        refused.keys().collect::<Vec<_>>(),
        ["src/lib.rs"],
        "{refused:?}"
    );
    assert!(refused["src/lib.rs"]
        .iter()
        .all(|r| r.contains("more than 10000 module files")));
}

/// The limit counts a file once for each module that declares it, not once for each file: the
/// repeated declarations of one file reach it. The refusal comes from the second and later readings
/// of `src/g/h.rs` (`mod x;` there), and it is the report of that file that holds it.
#[test]
fn the_limit_counts_a_file_once_for_each_module_that_declares_it() {
    assert!(
        limit_refusals(&repeated(4_999, 1)).is_empty(),
        "10,000 reads are within the limit"
    );
    let refused = limit_refusals(&repeated(4_999, 2));
    assert_eq!(
        refused.keys().collect::<Vec<_>>(),
        ["src/g/h.rs"],
        "{refused:?}"
    );
    let refused = limit_refusals(&repeated(5_000, 0));
    assert_eq!(
        refused.keys().collect::<Vec<_>>(),
        ["src/g/h.rs"],
        "{refused:?}"
    );
    // Few distinct files, many readings: the files are read and charged as before the limit.
    let few = scan_sources(&repeated(10, 0), &Options::default());
    assert!(
        few["src/g/h/x.rs"].capabilities.contains("fs") && few["src/g/h.rs"].refusals.is_empty()
    );
}
