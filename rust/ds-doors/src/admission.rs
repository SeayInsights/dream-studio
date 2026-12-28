//! `core/work_orders/admission.py`: whether a proposed task may be filed at all.
//!
//! The verdicts are built as JSON values in Python's key order because they are printed.

use std::path::Path;
use std::sync::OnceLock;

use ds_authority::close_gates::check_token;
use ds_authority::pytext;
use ds_checks::executor::{cmd_argv, CmdForm};
use regex::Regex;
use serde_json::{json, Map, Value};

/// Minimum characters for a declared reason.
const MIN_WHY: usize = 20;

pub const DECLARED_PREFIX: &str = "Filed with no executable criterion, on a declared reason:";

/// `" ".join(text.split())`.
pub fn squash(text: &str) -> String {
    text.split(pytext::is_space)
        .filter(|p| !p.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

/// `compose_declared_reason`.
pub fn compose_declared_reason(description: Option<&str>, why: Option<&str>) -> String {
    let declared = squash(why.unwrap_or(""));
    if declared.is_empty() {
        return description.unwrap_or("").to_string();
    }
    let body = description.unwrap_or("").trim_end_matches(pytext::is_space);
    let separator = if body.is_empty() { "" } else { "\n\n" };
    format!("{body}{separator}{DECLARED_PREFIX} {declared}")
}

/// `declared_reason`: the reason `compose_declared_reason` folded into a description, or "".
pub fn declared_reason(description: Option<&str>) -> String {
    let text = description.unwrap_or("");
    match text.rfind(DECLARED_PREFIX) {
        None => String::new(),
        Some(i) => squash(&text[i + DECLARED_PREFIX.len()..]),
    }
}

fn path_token() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(r"[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+\.[A-Za-z0-9]+").expect("path token")
    })
}

/// `paths_named`: repo paths a finding's prose names, kept only when they exist.
pub fn paths_named(text: &str, repo_root: &Path) -> Vec<String> {
    let mut found: Vec<String> = Vec::new();
    for m in path_token().find_iter(text) {
        let candidate = m
            .as_str()
            .replace('\\', "/")
            .trim_start_matches(['.', '/'])
            .to_string();
        if found.contains(&candidate) {
            continue;
        }
        if repo_root.join(&candidate).is_file() {
            found.push(candidate);
        }
    }
    found
}

fn normalised(title: &str) -> String {
    squash(title).to_lowercase()
}

/// `has_executable_criterion`.
pub fn has_executable_criterion(criteria: Option<&str>) -> bool {
    pytext::splitlines(criteria.unwrap_or(""))
        .iter()
        .any(|l| check_token(l).is_some())
}

fn test_check() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"TEST-CHECK\s*:\s*(.*)$").expect("test check"))
}

fn strip_quotes(s: &str) -> &str {
    s.trim_matches(['`', '"', '\''])
}

/// `unrunnable_target`: the first TEST-CHECK target that names a file which does not exist.
pub fn unrunnable_target(criteria: Option<&str>, project_root: Option<&Path>) -> Option<String> {
    for line in pytext::splitlines(criteria.unwrap_or("")) {
        let Some(m) = test_check().captures(line) else {
            continue;
        };
        let expr = pytext::strip(m.get(1).map_or("", |g| g.as_str()));
        match cmd_argv(expr) {
            CmdForm::Problem("empty", _) => return Some("(nothing after TEST-CHECK: cmd:)".into()),
            CmdForm::Problem(_, _) => {
                let rest = pytext::strip(expr.get(4..).unwrap_or(""));
                return Some(format!("cmd: {rest}"));
            }
            CmdForm::Argv(_) => continue,
            CmdForm::NotCmd => {}
        }
        let first = expr.split(pytext::is_space).find(|p| !p.is_empty());
        let raw = first.map(|f| strip_quotes(pytext::strip(f))).unwrap_or("");
        if raw.is_empty() {
            return Some("(nothing after TEST-CHECK:)".into());
        }
        if raw.starts_with("::") {
            continue;
        }
        let target = strip_quotes(pytext::strip(raw.split("::").next().unwrap_or("")));
        if target.is_empty() {
            return Some("(nothing after TEST-CHECK:)".into());
        }
        let looks_like_a_path =
            target.contains('/') || target.contains('\\') || target.ends_with(".py");
        if !looks_like_a_path {
            return Some(target.to_string());
        }
        let base = project_root.map(Path::to_path_buf).unwrap_or_default();
        if !base.join(target).is_file() {
            return Some(target.to_string());
        }
    }
    None
}

/// `criterion_refusal(acceptance_criteria, why=, description=, project_root=)`.
pub fn criterion_refusal(
    criteria: Option<&str>,
    why: Option<&str>,
    description: Option<&str>,
    project_root: Option<&Path>,
) -> Option<Value> {
    let why = match why {
        Some(w) if !w.is_empty() => w.to_string(),
        _ => declared_reason(description),
    };
    criterion_check(criteria, Some(&why), project_root)
}

fn criterion_check(
    criteria: Option<&str>,
    why: Option<&str>,
    project_root: Option<&Path>,
) -> Option<Value> {
    const CHECK: &str = "a-criterion-nobody-can-run";
    if has_executable_criterion(criteria) {
        if let Some(bad) = unrunnable_target(criteria, project_root) {
            return Some(json!({
                "check": CHECK,
                "reason": format!(
                    "TEST-CHECK names {}, which is not a file that exists and not a \
                     `::node_id`. A criterion nothing can run cannot fail for the right \
                     reason, so a close that turns on it reports the paperwork rather than \
                     the code. Point it at a test file that exists, or use SQL-CHECK, or -- \
                     for code not written yet -- file test-first with `add-task \
                     --scaffold-test PATH`, or declare a reason with --why.",
                    pytext::repr_str(&bad)
                ),
            }));
        }
        return None;
    }
    let declared = squash(why.unwrap_or(""));
    let n = declared.chars().count();
    if n >= MIN_WHY {
        return None;
    }
    if n > 0 {
        return Some(json!({
            "check": CHECK,
            "reason": format!(
                "no executable criterion, and the declared reason is {n} characters -- \
                 {MIN_WHY} are required, because a reason shorter than that is a shrug, and \
                 an escape hatch that costs nothing becomes the norm"
            ),
        }));
    }
    Some(json!({
        "check": CHECK,
        "reason": format!(
            "no executable criterion and no declared reason. A task nobody can check is a \
             claim that gets marked done by reading -- name a TEST-CHECK or SQL-CHECK, or \
             declare in at least {MIN_WHY} characters why this claim cannot be computed"
        ),
    }))
}

fn boundary_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(r"Module boundary:\s*([^.\n]+(?:\.[a-z]+[^.\n]*)*)").expect("boundary")
    })
}

fn bare_path_name() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"^[A-Za-z0-9_-]+$").expect("bare path"))
}

/// `is_boundary_path`.
pub fn is_boundary_path(part: &str) -> bool {
    if part.is_empty() {
        return false;
    }
    part.contains('/') || part.contains('.') || bare_path_name().is_match(part)
}

/// `boundary_globs`: a description's `Module boundary: a, b, c.` clause as path prefixes.
pub fn boundary_globs(description: &str) -> Vec<String> {
    let Some(m) = boundary_re().captures(description) else {
        return Vec::new();
    };
    m[1].split(',')
        .map(|p| pytext::strip(pytext::strip(p).trim_end_matches('.')).to_string())
        .filter(|p| is_boundary_path(p))
        .collect()
}

fn join_first(items: &[String], n: usize) -> String {
    items.iter().take(n).cloned().collect::<Vec<_>>().join(", ")
}

fn boundary_check(paths: &[String], description: &str) -> (Option<Value>, Option<Value>) {
    let paths: Vec<&String> = paths
        .iter()
        .filter(|p| !pytext::strip(p).is_empty())
        .collect();
    if paths.is_empty() {
        return (None, None);
    }
    let paths: Vec<String> = paths.into_iter().cloned().collect();
    let globs = boundary_globs(description);
    if globs.is_empty() {
        return (
            None,
            Some(json!({
                "check": "a-finding-filed-on-the-wrong-work-order",
                "reason": format!(
                    "this work order declares no `Module boundary:` clause, so whether {} \
                     belongs to it cannot be judged. Attribution is UNKNOWN, not confirmed \
                     -- declare a boundary with `ds work-order create --module-boundary` to \
                     have it checked",
                    join_first(&paths, 3)
                ),
            })),
        );
    }
    let inside = paths.iter().any(|p| {
        globs
            .iter()
            .any(|g| p.replace('\\', "/").starts_with(g.as_str()))
    });
    if inside {
        return (None, None);
    }
    (
        Some(json!({
            "check": "a-finding-filed-on-the-wrong-work-order",
            "reason": format!(
                "none of {} falls inside this work order's boundary ({}). A finding about \
                 another module's code filed here makes this work order un-closable for work \
                 it never owned -- register it against the work order whose boundary \
                 contains the file",
                join_first(&paths, 3),
                join_first(&globs, 3)
            ),
        })),
        None,
    )
}

/// The open tasks' criteria by normalised text, with the title that holds each (a later task
/// with the same criterion replaces the title, as a dict comprehension does).
pub type ExistingCriteria = Vec<(String, String)>;

fn duplicate_check(
    title: &str,
    existing_titles: &[String],
    criteria: Option<&str>,
    existing_criteria: &ExistingCriteria,
) -> (Option<Value>, Option<Value>) {
    let mine_title = normalised(title);
    if existing_titles.iter().any(|t| normalised(t) == mine_title) {
        return (
            Some(json!({
                "check": "a-finding-already-filed",
                "reason": "a task with this title is already on this work order. Re-filing it \
                           adds a second row for one finding, and the count of open work stops \
                           meaning anything",
            })),
            None,
        );
    }
    if has_executable_criterion(criteria) {
        let mine = normalised(criteria.unwrap_or(""));
        let mut already: Vec<(String, String)> = Vec::new();
        for (c, t) in existing_criteria {
            if !has_executable_criterion(Some(c)) {
                continue;
            }
            let key = normalised(c);
            match already.iter_mut().find(|(k, _)| *k == key) {
                Some(slot) => slot.1 = t.clone(),
                None => already.push((key, t.clone())),
            }
        }
        if let Some((_, holder)) = already.iter().find(|(k, _)| *k == mine) {
            let held_by = if holder.is_empty() {
                String::new()
            } else {
                let cut: String = holder.chars().take(80).collect();
                format!(" It is carried by the open task \"{cut}\".")
            };
            let shown: String = pytext::strip(criteria.unwrap_or(""))
                .chars()
                .take(120)
                .collect();
            let mut m = Map::new();
            m.insert("check".into(), json!("a-finding-already-filed"));
            m.insert("observed".into(), json!(true));
            m.insert(
                "holder".into(),
                if holder.is_empty() {
                    Value::Null
                } else {
                    json!(holder)
                },
            );
            m.insert(
                "reason".into(),
                json!(format!(
                    "an open task on this work order already carries this exact acceptance \
                     criterion ({shown}).{held_by} One check run will mark both done, so \
                     neither can fail independently of the other. That is correct when the \
                     check genuinely exercises both changes and wrong when this is the \
                     earlier finding reworded -- and which one it is cannot be told from a \
                     title and a criterion, so it is reported rather than decided. Confirm \
                     the check covers both, or give this one a criterion that distinguishes it"
                )),
            );
            return (None, Some(Value::Object(m)));
        }
    }
    (None, None)
}

/// What `admit_task` needs to know about the work order it files under.
pub struct Context<'a> {
    pub work_order_description: &'a str,
    pub existing_titles: &'a [String],
    pub existing_criteria: &'a ExistingCriteria,
    pub target_paths: &'a [String],
    pub project_root: Option<&'a Path>,
}

/// `admit_task`: `{"admitted", "refusals", "unknowns"}`. Never files, never deletes.
pub fn admit_task(
    title: &str,
    criteria: Option<&str>,
    why: Option<&str>,
    ctx: &Context<'_>,
) -> Value {
    let mut refusals = Vec::new();
    let mut unknowns = Vec::new();
    if let Some(c) = criterion_check(criteria, why, ctx.project_root) {
        refusals.push(c);
    }
    for (refusal, unknown) in [
        duplicate_check(title, ctx.existing_titles, criteria, ctx.existing_criteria),
        boundary_check(ctx.target_paths, ctx.work_order_description),
    ] {
        refusals.extend(refusal);
        unknowns.extend(unknown);
    }
    json!({"admitted": refusals.is_empty(), "refusals": refusals, "unknowns": unknowns})
}
