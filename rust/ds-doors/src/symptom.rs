//! The originating-symptom checks of `core/work_orders/close_gates.py`:
//! `_check_originating_symptom`, `symptom_has_executable_check` and `symptom_check_detail`.
//!
//! A defect work order's symptom is a root-cause check re-run at close. A line `SQL-CHECK: <sql>`
//! runs against the authority on a read-only connection, `TEST-CHECK: <expr>` runs through the
//! executable-check runner in the work order's own repository, any other well-formed
//! `<KIND>-CHECK:` line is refused (a token nobody evaluates reproduces nothing), and everything
//! else is prose.
//!
//! # What is not ported
//!
//! `symptom_check_detail` reports, per SQL-CHECK, `diff_related`: whether a table the SQL reads
//! appears in the diff of the work order's commits. Python builds that diff with
//! `_collect_git_commits`, which runs every commit through `diff_condense.condense`, and
//! `condense` decides what is noise by parsing Python source with `ast` (a file whose syntax
//! tree is identical before and after is replaced by one summary line) and prepends a line of
//! function-level changes from `ast`. A table name can appear in, or vanish from, that text
//! depending on those decisions, so no other parser reproduces the answer. This port therefore
//! does everything up to the diff, which is all that decides whether there is one: it finds the
//! commits exactly as `_collect_git_commits` does, answers `diff_related: null` itself when
//! there are none (or the SQL reads no table), and returns [`Unsupported`] when there is a diff
//! to search rather than guess. [`symptom_check_detail`] is advisory in Python (it never changes
//! the gate outcome), so a caller can fall back to Python for that one line.

use std::path::Path;
use std::sync::OnceLock;
use std::time::Duration;

use ds_authority::error::py_message;
use ds_authority::pytext;
use ds_checks::{run_sql_check, run_test_check, Options};
use regex::Regex;
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Map, Value};
use thiserror::Error;

use crate::gitx;

/// `_SYMPTOM_KINDS`.
const KINDS: [&str; 2] = ["SQL", "TEST"];

/// What `run_sql_check` reports for a query that returns no row.
const NO_ROWS: &str = "SQL-CHECK returned no rows \u{2014} condition false";

/// A question this port will not answer rather than guess.
#[derive(Debug, Error)]
#[error("{0}")]
pub struct Unsupported(pub String);

fn check_line() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"^([A-Z][A-Z0-9_]*)-CHECK:\s*(.*)$").expect("check line pattern"))
}

/// `_CHECK_LINE.match(line)`: the kind and the expression of a `<KIND>-CHECK:` line.
fn parse(line: &str) -> Option<(String, String)> {
    let caps = check_line().captures(line)?;
    Some((caps[1].to_uppercase(), pytext::strip(&caps[2]).to_string()))
}

/// Opened as Python opens it: `sqlite3.connect(f"file:{db}?mode=ro", uri=True)`.
fn open_ro(db: &Path) -> Result<Connection, String> {
    let uri = format!("file:{}?mode=ro", db.display());
    Connection::open_with_flags(
        &uri,
        OpenFlags::SQLITE_OPEN_READ_WRITE
            | OpenFlags::SQLITE_OPEN_CREATE
            | OpenFlags::SQLITE_OPEN_URI,
    )
    .map_err(|e| {
        let message = py_message(&e);
        message
            .strip_suffix(&format!(": {uri}"))
            .unwrap_or(&message)
            .to_string()
    })
}

/// `repr` of the value a falsy SQL result had.
fn repr_value(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        Value::Number(n) => match n.as_i64() {
            Some(i) => i.to_string(),
            None => pytext::repr_float(n.as_f64().unwrap_or(0.0)),
        },
        // A falsy text is `''`. A falsy blob arrives already as its `repr`.
        Value::String(s) if s.starts_with("b'") || s.starts_with("b\"") => s.clone(),
        Value::String(s) => pytext::repr_str(s),
        other => other.to_string(),
    }
}

/// `_check_originating_symptom(symptom, db_path, project_root=...)`: the reason the symptom's
/// first check fails, or `None` when every check holds (or the symptom has none).
pub fn check_originating_symptom(
    symptom: &str,
    db: &Path,
    project_root: Option<&Path>,
    opts: &Options,
) -> Option<String> {
    let mut opened = false;
    for raw in pytext::splitlines(symptom) {
        let line = pytext::strip(raw);
        let Some((kind, expr)) = parse(line) else {
            continue; // prose
        };
        if !KINDS.contains(&kind.as_str()) {
            return Some(format!(
                "originating_symptom: unrecognised check kind {} -- this path evaluates \
                 {}. Refused rather than skipped: a token nobody evaluates is a symptom that \
                 cannot reproduce anything.",
                pytext::repr_str(&format!("{kind}-CHECK")),
                KINDS
                    .iter()
                    .map(|k| format!("{k}-CHECK"))
                    .collect::<Vec<_>>()
                    .join(", ")
            ));
        }
        if kind == "TEST" {
            let result = run_test_check(&expr, project_root, opts);
            if result.get("passed") != Some(&Value::Bool(true)) {
                let detail = ["error", "result"]
                    .iter()
                    .filter_map(|k| result.get(*k))
                    .find_map(|v| v.as_str().filter(|s| !s.is_empty()))
                    .unwrap_or("no detail");
                return Some(format!(
                    "originating_symptom: TEST-CHECK still failing \u{2014} {}: {}",
                    pytext::repr_str(&expr),
                    detail.chars().take(200).collect::<String>()
                ));
            }
            continue;
        }
        if !opened {
            if let Err(e) = open_ro(db) {
                return Some(format!(
                    "originating_symptom: could not open DB for symptom check: {e}"
                ));
            }
            opened = true;
        }
        let result = run_sql_check(&expr, db);
        match result.get("error").and_then(Value::as_str) {
            Some(NO_ROWS) => {
                return Some(format!(
                    "originating_symptom: SQL-CHECK still failing \u{2014} {} returned None",
                    pytext::repr_str(&expr)
                ));
            }
            Some(message) => {
                return Some(format!(
                    "originating_symptom: SQL-CHECK error \u{2014} {message}"
                ));
            }
            None => {}
        }
        if result.get("passed") != Some(&Value::Bool(true)) {
            let value = result.get("result").unwrap_or(&Value::Null);
            return Some(format!(
                "originating_symptom: SQL-CHECK still failing \u{2014} {} returned {}",
                pytext::repr_str(&expr),
                repr_value(value)
            ));
        }
    }
    None
}

/// `symptom_has_executable_check(symptom)`: the symptom carries a check this path can run.
pub fn symptom_has_executable_check(symptom: &str) -> bool {
    pytext::splitlines(symptom).into_iter().any(|raw| {
        parse(pytext::strip(raw)).is_some_and(|(kind, _)| KINDS.contains(&kind.as_str()))
    })
}

/// What `_collect_git_commits` finds before it builds a diff.
enum Evidence {
    /// No commit references the work order: Python returns `None`.
    None,
    /// Commits exist: Python returns their condensed diff text.
    Diff,
}

/// `_collect_git_commits` up to the point where it has the commits, as far as the answer
/// ("is there a diff?") goes. `Err` when Python's own answer is an error string whose text this
/// port cannot reproduce.
fn collect_evidence(
    root: &Path,
    work_order_id: &str,
    title: Option<&str>,
) -> Result<Evidence, Unsupported> {
    let short_id: String = work_order_id.chars().take(8).collect();
    let mut patterns = vec![
        work_order_id.to_string(),
        short_id.clone(),
        format!("Work-Order: {work_order_id}"),
    ];
    if let Some(title) = title.filter(|t| !t.is_empty()) {
        let token = pytext::strip(title.split(" - ").next().unwrap_or("")).to_string();
        if !token.is_empty() && !patterns.contains(&token) {
            patterns.push(token);
        }
    }
    // Any exception here makes Python return "(error collecting git commits: <text>)", a diff
    // whose text is the platform's wording of the failure.
    let failed = |what: &str, f: gitx::Fail| {
        Unsupported(format!(
            "git could not run for {what} ({f:?}); Python answers with the text of that error, \
             which this port cannot reproduce"
        ))
    };
    let mut lines: Vec<String> = Vec::new();
    for pattern in &patterns {
        let grep = format!("--grep={pattern}");
        let out = gitx::run(
            Some(root),
            &["log", "--all", "--fixed-strings", &grep, "--format=%H"],
            Duration::from_secs(30),
        )
        .map_err(|f| failed("git log", f))?;
        if !pytext::strip(&out.stdout).is_empty() {
            lines = split(&out.stdout);
            break;
        }
    }
    if lines.is_empty() {
        // Pattern 5: a branch whose name holds the short or full id. Best effort: any failure
        // inside leaves the lines as they were.
        let _ = (|| -> Result<(), gitx::Fail> {
            let branches = gitx::run(
                Some(root),
                &["branch", "--all", "--format=%(refname:short)"],
                Duration::from_secs(15),
            )?;
            let matching: Vec<&str> = pytext::splitlines(&branches.stdout)
                .into_iter()
                .filter(|b| b.contains(&short_id) || b.contains(work_order_id))
                .map(pytext::strip)
                .collect();
            for branch in matching.into_iter().take(3) {
                let out = gitx::run(
                    Some(root),
                    &["log", branch, "--format=%H", "--max-count=20"],
                    Duration::from_secs(15),
                )?;
                if !pytext::strip(&out.stdout).is_empty() {
                    lines = split(&out.stdout);
                    break;
                }
            }
            Ok(())
        })();
    }
    // `for commit_hash in lines[:10]: if not commit_hash.strip(): continue`
    if lines.iter().take(10).all(|l| pytext::strip(l).is_empty()) {
        return Ok(Evidence::None);
    }
    Ok(Evidence::Diff)
}

/// `stdout.strip().splitlines()`.
fn split(stdout: &str) -> Vec<String> {
    pytext::splitlines(pytext::strip(stdout))
        .into_iter()
        .map(str::to_string)
        .collect()
}

/// `symptom_check_detail(symptom, db_path, work_order_id=..., project_root=..., title=...)`.
///
/// Each `SQL-CHECK:` line with its live result. See the module notes for the one case it refuses.
pub fn symptom_check_detail(
    symptom: &str,
    db: &Path,
    work_order_id: Option<&str>,
    project_root: Option<&Path>,
    title: Option<&str>,
) -> Result<Vec<Value>, Unsupported> {
    let Ok(conn) = open_ro(db) else {
        return Ok(Vec::new());
    };
    drop(conn);
    let table = Regex::new(r"(?i)\b(?:FROM|JOIN|INTO|UPDATE)\s+([A-Za-z_][A-Za-z0-9_]*)")
        .expect("table pattern");
    // Collected once, and only when some entry has a table to look for.
    let mut evidence: Option<Evidence> = None;
    let mut details = Vec::new();
    for raw in pytext::splitlines(symptom) {
        let line = pytext::strip(raw);
        if !line.to_uppercase().starts_with("SQL-CHECK:") {
            continue;
        }
        let sql =
            pytext::strip(&line.chars().skip("SQL-CHECK:".len()).collect::<String>()).to_string();
        let mut tables: Vec<String> = table
            .captures_iter(&sql)
            .map(|c| c[1].to_string())
            .collect();
        tables.sort();
        tables.dedup();
        if !tables.is_empty() {
            if let (Some(wo), Some(root)) = (work_order_id.filter(|w| !w.is_empty()), project_root)
            {
                if evidence.is_none() {
                    evidence = Some(collect_evidence(root, wo, title)?);
                }
                if matches!(evidence, Some(Evidence::Diff)) {
                    return Err(Unsupported(format!(
                        "the work order's commits have a diff to search for {} and Python condenses \
                         it with `ast`-based decisions this port cannot reproduce (diff_related)",
                        tables.join(", ")
                    )));
                }
            }
        }
        let mut entry = Map::new();
        entry.insert("sql".into(), json!(sql));
        entry.insert("tables".into(), json!(tables));
        entry.insert("trivially_true".into(), json!(tables.is_empty()));
        entry.insert("diff_related".into(), Value::Null);
        let result = run_sql_check(&sql, db);
        match result.get("error").and_then(Value::as_str) {
            Some(NO_ROWS) => {
                entry.insert("value".into(), Value::Null);
                entry.insert("passed".into(), json!(false));
            }
            Some(message) => {
                entry.insert("value".into(), Value::Null);
                entry.insert("passed".into(), json!(false));
                entry.insert("error".into(), json!(message));
            }
            None => {
                entry.insert(
                    "value".into(),
                    result.get("result").cloned().unwrap_or(Value::Null),
                );
                entry.insert(
                    "passed".into(),
                    json!(result.get("passed") == Some(&json!(true))),
                );
            }
        }
        details.push(Value::Object(entry));
    }
    Ok(details)
}
