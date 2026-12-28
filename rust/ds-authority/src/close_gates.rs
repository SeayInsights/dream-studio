//! The deterministic close gates of a work order: the ones that are a pure function of the
//! authority database.
//!
//! This ports the NON-EXECUTING preview of `core/work_orders/close_main.py`
//! (`check_close_gates(run_checks=False, read_planning_dir=False)`, i.e.
//! `_preview_without_running_checks`) together with the gate predicates in
//! `core/work_orders/close_gates.py` it calls, `structural_invariants.check_structure`,
//! `change_impact.check_change_impact_affirmed`, `brief_currency.currency_failure` and
//! `close_gates._check_tasks_done`. The result has the shape Python returns: the work-order
//! metadata, one `{gate, status, failures, not_run}` record per gate, `gate_failures`,
//! `gates_not_run`, `overall` and `gates_pass`, with the failure wording copied.
//!
//! # What is ported
//!
//! - the type's pre/post gates that read only the authority: `design_brief_locked` (with its
//!   currency rule), `api_contract_exists`, `api_contract_and_security_review`,
//!   `security_scan`, `independent_review`, `all_tests_pass` and the unrecognised-gate refusal;
//! - the always-on `executable_ac` (as a preview: the checks are parsed, not run);
//! - `change_impact_affirmed`, `structural_invariants` (with the recorded exception),
//!   `phase` (the transition table) and the `checkout_binding` note;
//! - `tasks_done` (`check_tasks_done`), which the preview does not include but `close` does.
//!
//! # What is NOT ported, and why
//!
//! - TEST-CHECK execution (`run_executable_checks`, `all_tests_pass` when it runs, the
//!   originating-symptom re-run): a subprocess. In the preview they are `not_run`, as in Python.
//! - SQL-CHECK execution: the query is authored text, and Python's own preview refuses to run
//!   it for the same reason; it is `not_run` here too.
//! - provenance staleness (`wo_commits_after`) and `_delivered_state_hint`: `git log`. In the
//!   preview Python records the same "not checked" note, which is ported.
//! - the gates that read `.planning` on disk (`spec_approved`, `design_critique`,
//!   `game_validate`, `anti_slop_passed`, `independent_review_passed`): Python reports them
//!   `not_run` when it has no project directory, and so does this port (it never reads a file).
//! - the main-CI gate (`main_ci_blocks_close`, the GitHub API), the independent-review run
//!   (`verify_work_order`, an LLM grader) and the close itself (`close_work_order`, which writes
//!   events): none is a function of the database alone.
//! - `design_brief_staling_types()` reads the pack manifests on disk; this port takes the list
//!   as an argument and defaults to the three built-in types that stale a brief.
//!
//! Where Python raises on a stored value of the wrong type (`AttributeError`, `TypeError`),
//! this port returns `AuthorityError::Unsupported` rather than invent a verdict.

use std::collections::HashSet;
use std::sync::OnceLock;

use regex::Regex;
use rusqlite::types::Value as Sql;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Map, Value};

use crate::artifacts::{get_wo_artifact, get_wo_artifact_envelope};
use crate::error::{is_operational, py_exception_class, py_message, AuthorityError, Result};
use crate::lifecycle::transition_refusal;
use crate::pyjson::{self, LoadError, PyJson};
use crate::pytext;

pub const GATE_PASS: &str = "pass";
pub const GATE_FAIL: &str = "fail";
pub const GATE_NOT_RUN: &str = "not_run";

/// Artifacts stored before this date carry no provenance envelope through no fault of their
/// own; a work order created on or after it should have one.
pub const PROVENANCE_CUTOVER: &str = "2026-08-19";

/// Every gate name `run_gate_check` can evaluate; anything else fails closed.
pub const KNOWN_GATES: &[&str] = &[
    "all_tests_pass",
    "anti_slop_passed",
    "api_contract_and_security_review",
    "api_contract_exists",
    "design_brief_locked",
    "design_critique",
    "game_validate",
    "independent_review",
    "independent_review_passed",
    "security_scan",
    "spec_approved",
];

/// The built-in work-order types whose closing means the design surface moved.
pub const BUILTIN_BRIEF_STALING_TYPES: &[&str] = &["saas_feature", "ui_component", "ui_page"];

const IMPACT_AFFIRM_ENFORCED_AFTER: &str = "2026-08-02";
const RATIFY_ENFORCED_AFTER: &str = "2026-08-02";

/// What a caller can vary about the preview.
#[derive(Debug, Clone)]
pub struct PreviewOptions {
    /// `design_brief_staling_types()`: the types whose closing stales a locked brief.
    pub staling_types: Vec<String>,
}

impl Default for PreviewOptions {
    fn default() -> Self {
        Self {
            staling_types: BUILTIN_BRIEF_STALING_TYPES
                .iter()
                .map(|s| s.to_string())
                .collect(),
        }
    }
}

/// One previewed gate: `fail` if anything objected, else `not_run` if any part went
/// unevaluated, else `pass`.
#[derive(Debug, Clone, PartialEq)]
pub struct GateOutcome {
    pub gate: String,
    pub status: &'static str,
    pub failures: Vec<String>,
    pub not_run: Vec<String>,
}

impl GateOutcome {
    fn to_json(&self) -> Value {
        json!({"gate": self.gate, "status": self.status,
               "failures": self.failures, "not_run": self.not_run})
    }
}

pub fn gate_outcome(gate: &str, failures: Vec<String>, not_run: Vec<String>) -> GateOutcome {
    let status = if !failures.is_empty() {
        GATE_FAIL
    } else if !not_run.is_empty() {
        GATE_NOT_RUN
    } else {
        GATE_PASS
    };
    GateOutcome {
        gate: gate.to_string(),
        status,
        failures,
        not_run,
    }
}

// ---------------------------------------------------------------------------------------
// Values read from the database
// ---------------------------------------------------------------------------------------

fn unsupported<T>(why: impl Into<String>) -> Result<T> {
    Err(AuthorityError::Unsupported(why.into()))
}

/// A SQLite value as the JSON Python's `json.dumps` would write for the same column.
fn sql_json(v: &Sql) -> Result<Value> {
    Ok(match v {
        Sql::Null => Value::Null,
        Sql::Integer(i) => json!(i),
        Sql::Real(f) => json!(f),
        Sql::Text(t) => json!(t),
        Sql::Blob(_) => return unsupported("a BLOB where the gates expect text"),
    })
}

/// `str(value)` of a column.
pub(crate) fn sql_str(v: &Sql) -> Result<String> {
    Ok(match v {
        Sql::Null => "None".into(),
        Sql::Integer(i) => i.to_string(),
        Sql::Real(f) => pytext::repr_float(*f),
        Sql::Text(t) => t.clone(),
        Sql::Blob(_) => return unsupported("a BLOB where the gates expect text"),
    })
}

/// `repr(value)` of a column.
fn sql_repr(v: &Sql) -> Result<String> {
    Ok(match v {
        Sql::Text(t) => pytext::repr_str(t),
        other => sql_str(other)?,
    })
}

/// Python truthiness of a column.
pub(crate) fn sql_truthy(v: &Sql) -> bool {
    match v {
        Sql::Null => false,
        Sql::Integer(i) => *i != 0,
        Sql::Real(f) => *f != 0.0,
        Sql::Text(t) => !t.is_empty(),
        Sql::Blob(b) => !b.is_empty(),
    }
}

/// `s[:n]` by code points.
pub(crate) fn head(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

fn text_of(v: &Sql, what: &str) -> Result<Option<String>> {
    match v {
        Sql::Null => Ok(None),
        Sql::Text(t) => Ok(Some(t.clone())),
        _ => unsupported(format!("{what} is not text")),
    }
}

/// `_wo_created_at`: a work order's `created_at`, or `None` when unavailable.
pub(crate) fn wo_created_at(conn: &Connection, work_order_id: &str) -> Result<Option<String>> {
    let row = conn
        .query_row(
            "SELECT created_at FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| r.get::<_, Sql>(0),
        )
        .optional();
    match row {
        Err(_) | Ok(None) => Ok(None),
        Ok(Some(v)) => text_of(&v, "created_at"),
    }
}

/// A task as `_read_wo_tasks` returns it.
#[derive(Debug, Clone, PartialEq)]
pub struct Task {
    pub task_id: Sql,
    pub title: Sql,
    pub description: String,
    pub status: Sql,
    pub acceptance_criteria: String,
}

/// `_read_wo_tasks`: the work order's tasks in creation order.
pub fn read_wo_tasks(conn: &Connection, work_order_id: &str) -> Result<Vec<Task>> {
    let mut has_ac = false;
    {
        let mut stmt = conn.prepare("PRAGMA table_info(business_tasks)")?;
        let names = stmt.query_map([], |r| r.get::<_, String>(1))?;
        for n in names {
            if n? == "acceptance_criteria" {
                has_ac = true;
            }
        }
    }
    let cols = if has_ac {
        "task_id, title, description, status, acceptance_criteria"
    } else {
        "task_id, title, description, status"
    };
    let mut stmt = conn.prepare(&format!(
        "SELECT {cols} FROM business_tasks WHERE work_order_id = ? ORDER BY created_at ASC"
    ))?;
    let rows = stmt.query_map([work_order_id], |r| {
        let description: Sql = r.get(2)?;
        let ac: Sql = if has_ac { r.get(4)? } else { Sql::Null };
        Ok((
            r.get::<_, Sql>(0)?,
            r.get::<_, Sql>(1)?,
            description,
            r.get::<_, Sql>(3)?,
            ac,
        ))
    })?;
    let mut out = Vec::new();
    for row in rows {
        let (task_id, title, description, status, ac) = row?;
        out.push(Task {
            task_id,
            title,
            description: if sql_truthy(&description) {
                text_of(&description, "task description")?.unwrap_or_default()
            } else {
                String::new()
            },
            status,
            acceptance_criteria: if sql_truthy(&ac) {
                text_of(&ac, "acceptance_criteria")?.unwrap_or_default()
            } else {
                String::new()
            },
        });
    }
    Ok(out)
}

// ---------------------------------------------------------------------------------------
// Check lines (`verify_executor.check_lines`)
// ---------------------------------------------------------------------------------------

/// The characters Python's `re.IGNORECASE` lets `[A-Z]` match besides the ASCII letters.
fn is_ci_extra(c: char) -> bool {
    matches!(c, '\u{130}' | '\u{131}' | '\u{17f}' | '\u{212a}')
}

fn is_token_letter(c: char) -> bool {
    c.is_ascii_alphabetic() || is_ci_extra(c)
}

/// `str.upper()` for the characters a check token can hold.
fn token_upper(c: char) -> char {
    match c {
        '\u{131}' => 'I',
        '\u{17f}' => 'S',
        c if c.is_ascii() => c.to_ascii_uppercase(),
        c => c,
    }
}

/// Does `c` match the pattern literal `want` (an upper-case ASCII letter) under Python's
/// `re.IGNORECASE`?
fn ci_literal(c: char, want: char) -> bool {
    c.eq_ignore_ascii_case(&want) || (want == 'K' && c == '\u{212a}')
}

/// `check_token` + `.group(1).upper()`, `.group(2).strip()`: `(KIND-CHECK, expression)` for a
/// line naming a check, or `None`.
///
/// `^([A-Z][A-Z0-9_]*-CHECK):\s*(.*)` under `re.IGNORECASE`, applied to the stripped line.
pub fn check_token(raw_line: &str) -> Option<(String, String)> {
    let line = pytext::strip(raw_line);
    let chars: Vec<char> = line.chars().collect();
    if chars.is_empty() || !is_token_letter(chars[0]) {
        return None;
    }
    let mut i = 1;
    while i < chars.len()
        && (is_token_letter(chars[i]) || chars[i].is_ascii_digit() || chars[i] == '_')
    {
        i += 1;
    }
    let tail: Vec<char> = "-CHECK:".chars().collect();
    if chars.len() < i + tail.len() {
        return None;
    }
    for (k, want) in tail.iter().enumerate() {
        let c = chars[i + k];
        let ok = if *want == '-' || *want == ':' {
            c == *want
        } else {
            ci_literal(c, *want)
        };
        if !ok {
            return None;
        }
    }
    let kind: String = chars[..i + 6].iter().map(|c| token_upper(*c)).collect();
    let rest: String = chars[i + 7..].iter().collect();
    Some((kind, pytext::strip(&rest).to_string()))
}

/// `check_lines(task)`.
pub fn check_lines(acceptance_criteria: &str) -> Vec<(String, String)> {
    pytext::splitlines(acceptance_criteria)
        .into_iter()
        .filter_map(check_token)
        .collect()
}

#[derive(Debug, Clone)]
struct Check {
    kind: String,
    expr: String,
    /// `passed`: `None` is "not run".
    passed: Option<bool>,
    error: Option<String>,
    not_run: bool,
}

/// `preview_executable_checks`, flattened in dict order: one entry per task TITLE (a later
/// task with the same title replaces the earlier task's checks, in the earlier one's slot,
/// as assigning a dict key does).
fn preview_checks(tasks: &[Task]) -> Result<Vec<Check>> {
    let mut by_title: Vec<(Sql, Vec<Check>)> = Vec::new();
    for task in tasks {
        let mut checks = Vec::new();
        for (token, expr) in check_lines(&task.acceptance_criteria) {
            if token == "TEST-CHECK" || token == "SQL-CHECK" {
                checks.push(Check {
                    kind: token,
                    expr,
                    passed: None,
                    error: None,
                    not_run: true,
                });
            } else {
                let error = format!(
                    "Unknown check kind: {} \u{2014} fail-closed",
                    pytext::repr_str(&token)
                );
                checks.push(Check {
                    kind: token,
                    expr,
                    passed: Some(false),
                    error: Some(error),
                    not_run: false,
                });
            }
        }
        if checks.is_empty() {
            continue;
        }
        match by_title.iter_mut().find(|(t, _)| *t == task.title) {
            Some(slot) => slot.1 = checks,
            None => by_title.push((task.title.clone(), checks)),
        }
    }
    Ok(by_title.into_iter().flat_map(|(_, c)| c).collect())
}

// ---------------------------------------------------------------------------------------
// Artifact helpers shared by the artifact gates
// ---------------------------------------------------------------------------------------

/// `_absent_and_unreadable` with no project directory, folded into the read it guards: the
/// stored artifact and its envelope, or `None` with a note when the authority holds no
/// artifact of this kind (it may exist on disk where this process cannot look).
fn artifact_or_not_run(
    conn: &Connection,
    work_order_id: &str,
    kind: &str,
    not_run: &mut Vec<String>,
    gate: &str,
) -> Result<Option<(String, Option<PyJson>)>> {
    let (content, envelope) = get_wo_artifact_envelope(conn, work_order_id, kind, "")?;
    match content {
        Some(content) => Ok(Some((content, envelope))),
        None => {
            not_run.push(format!(
                "{gate}: not evaluated -- no {kind} artifact in the authority, and its on-disk \
                 copy under .planning cannot be located: this process has no project directory \
                 to read it from"
            ));
            Ok(None)
        }
    }
}

/// `_disk_not_run`.
fn disk_not_run(not_run: &mut Vec<String>, gate: &str, what: &str) -> (bool, String) {
    not_run.push(format!(
        "{gate}: not evaluated -- it reads {what} from the project's .planning directory, and \
         this process has no project directory to read it from"
    ));
    (true, String::new())
}

/// `_envelope_absence_is_legacy`.
fn envelope_absence_is_legacy(conn: &Connection, work_order_id: &str) -> Result<bool> {
    Ok(match wo_created_at(conn, work_order_id)? {
        None => true,
        Some(created) => head(&created, 10).as_str() < PROVENANCE_CUTOVER,
    })
}

/// `_envelope_required`.
pub(crate) fn envelope_required(
    conn: &Connection,
    work_order_id: &str,
    envelope: &Option<PyJson>,
    artifact: &str,
    remedy: &str,
) -> Result<Option<String>> {
    // An envelope read back from storage always carries its marker key, so it is never empty.
    if envelope.is_some() {
        return Ok(None);
    }
    if envelope_absence_is_legacy(conn, work_order_id)? {
        return Ok(None);
    }
    Ok(Some(format!(
        "{artifact} lacks a provenance envelope. This work order postdates the provenance \
         cutover ({PROVENANCE_CUTOVER}), so its artifact should carry one \u{2014} an \
         envelope-less artifact is hand-written or half-written. {remedy}"
    )))
}

/// `_provenance_staleness(run_checks=False)`: the comparison needs `git log`, so the preview
/// only says it was not made, and only when there is a recorded commit to compare.
fn provenance_staleness_preview(
    envelope: &Option<PyJson>,
    not_run: &mut Vec<String>,
) -> Result<()> {
    let Some(env) = envelope else {
        return Ok(());
    };
    let Some(sha) = env.get("head_commit_sha") else {
        return Ok(());
    };
    if !sha.truthy() {
        return Ok(());
    }
    let Some(sha) = sha.as_str() else {
        return unsupported("head_commit_sha is not a string (Python slices it as one)");
    };
    not_run.push(format!(
        "provenance staleness not checked: comparing the artifact's recorded commit ({}) with \
         the repository needs `git log`, which a non-executing preview does not start",
        head(sha, 12)
    ));
    Ok(())
}

/// `evaluate_api_contract`.
///
/// Python also answers "api-contract.md not found" for a missing contract; both callers have
/// already turned a missing contract into a `not_run` note, so it is not reachable here.
pub(crate) fn evaluate_api_contract(
    text: &str,
    created_at: Option<&str>,
) -> Result<(bool, String)> {
    let grandfathered = match created_at {
        None => true,
        Some(c) => head(c, 10).as_str() < RATIFY_ENFORCED_AFTER,
    };
    if grandfathered {
        return Ok((true, String::new()));
    }
    let status = parse_spec_status(text);
    if status.as_deref() == Some("ratified") {
        return Ok((true, String::new()));
    }
    let shown = status.unwrap_or_else(|| "missing".into());
    Ok((
        false,
        format!(
            "linked spec is not Ratified (status={shown}); ratify the spec before close (see \
             docs/specs/README.md)"
        ),
    ))
}

/// Python's `\s`: Unicode white space and the four information separators.
pub(crate) const PY_S: &str = r"[\s\x1c-\x1f]";

fn status_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        // `[A-Za-z]` under re.IGNORECASE also matches U+0130, U+0131, U+017F and U+212A.
        Regex::new(&format!(
            r"(?mi)^{s}*[-*]?{s}*\**status\**{s}*:{s}*\**{s}*([A-Za-z\x{{130}}\x{{131}}\x{{17f}}\x{{212a}}]+)",
            s = PY_S
        ))
        .expect("status pattern")
    })
}

/// `str.lower()` of text made of the characters `[A-Za-z]` can match under IGNORECASE.
fn lower_status(s: &str) -> String {
    let mut out = String::new();
    for c in s.chars() {
        match c {
            '\u{130}' => out.push_str("i\u{307}"),
            '\u{212a}' => out.push('k'),
            c if c.is_ascii() => out.push(c.to_ascii_lowercase()),
            c => out.push(c),
        }
    }
    out
}

/// `parse_spec_status`.
pub fn parse_spec_status(text: &str) -> Option<String> {
    status_re().captures(text).map(|m| lower_status(&m[1]))
}

fn blocked_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        let i = r"[iI\x{130}\x{131}]";
        Regex::new(&format!(
            r"(?im)^{s}*(?:[-*]{s}*)?BLOCKED\b|\bBLOCKED{s}*:|\b(?:status|result|verd{i}ct|f{i}nd{i}ng)\b[^\n]*?:{s}*BLOCKED\b",
            s = PY_S,
            i = i
        ))
        .expect("blocked pattern")
    })
}

/// `is_security_blocked`.
pub fn is_security_blocked(content: &str) -> bool {
    blocked_re().is_match(content)
}

// ---------------------------------------------------------------------------------------
// The gate predicates
// ---------------------------------------------------------------------------------------

pub(crate) struct Ctx<'a> {
    pub(crate) conn: &'a Connection,
    pub(crate) work_order_id: &'a str,
    pub(crate) project_id: &'a Sql,
    pub(crate) staling_types: &'a [String],
}

/// `run_gate_check(run_checks=False, read_planning_dir=False)`: `(passed, reason)`, with
/// anything left unevaluated appended to `not_run`.
fn run_gate_check(
    ctx: &Ctx<'_>,
    gate_name: &str,
    not_run: &mut Vec<String>,
) -> Result<(bool, String)> {
    let (conn, wo) = (ctx.conn, ctx.work_order_id);
    match gate_name {
        "design_brief_locked" => design_brief_locked(ctx),
        "api_contract_exists" => {
            let Some((contract, env)) =
                artifact_or_not_run(conn, wo, "api_contract", not_run, gate_name)?
            else {
                return Ok((true, String::new()));
            };
            let missing = envelope_required(
                conn,
                wo,
                &env,
                "api-contract.md",
                "Regenerate the contract and store it via set_wo_artifact.",
            )?;
            if let Some(m) = missing {
                return Ok((false, format!("api_contract_exists: {m}")));
            }
            provenance_staleness_preview(&env, not_run)?;
            let created = wo_created_at(conn, wo)?;
            let (ok, reason) = evaluate_api_contract(&contract, created.as_deref())?;
            Ok(if ok {
                (true, String::new())
            } else {
                (false, format!("api_contract_exists: {reason}"))
            })
        }
        "api_contract_and_security_review" => {
            let Some((contract, _)) =
                artifact_or_not_run(conn, wo, "api_contract", not_run, gate_name)?
            else {
                return Ok((true, String::new()));
            };
            let created = wo_created_at(conn, wo)?;
            let (ok, reason) = evaluate_api_contract(&contract, created.as_deref())?;
            if !ok {
                return Ok((false, format!("api_contract_and_security_review: {reason}")));
            }
            // A scan that is absent leaves the gate unevaluated (the note is the verdict).
            artifact_or_not_run(conn, wo, "security_scan", not_run, gate_name)?;
            Ok((true, String::new()))
        }
        "spec_approved" => Ok(disk_not_run(not_run, gate_name, "spec.md")),
        "all_tests_pass" => {
            let tasks = read_wo_tasks(conn, wo)?;
            let checks = preview_checks(&tasks)?;
            let test_checks = checks.iter().filter(|c| c.kind == "TEST-CHECK").count();
            if test_checks > 0 {
                not_run.push(format!(
                    "all_tests_pass: {test_checks} TEST-CHECK(s) registered and not run -- \
                     running them starts a subprocess, which a non-executing preview does not \
                     do, so this gate has no verdict"
                ));
                return Ok((true, String::new()));
            }
            Ok((
                false,
                "all_tests_pass: UNVERIFIED \u{2014} no TEST-CHECK acceptance criteria are \
                 registered across this WO's tasks (or no db context to execute them). \
                 Register a TEST-CHECK AC (bare pytest node-id or 'cmd: ...') on a task, or \
                 attest a design-only WO via: ds work-order attest. The test-results.md string \
                 fallback is retired."
                    .into(),
            ))
        }
        "design_critique" => Ok(disk_not_run(not_run, gate_name, "design-critique.md")),
        "security_scan" => {
            let Some((content, env)) =
                artifact_or_not_run(conn, wo, "security_scan", not_run, gate_name)?
            else {
                return Ok((true, String::new()));
            };
            if let Some(m) = envelope_required(
                conn,
                wo,
                &env,
                "security-scan.md",
                "Re-run the security audit and store the result via set_wo_artifact.",
            )? {
                return Ok((false, format!("security_scan: {m}")));
            }
            provenance_staleness_preview(&env, not_run)?;
            if is_security_blocked(&content) {
                return Ok((
                    false,
                    "security_scan: security-scan.md reports a BLOCKED finding".into(),
                ));
            }
            Ok((true, String::new()))
        }
        "game_validate" => Ok(disk_not_run(not_run, gate_name, "game-validate.md")),
        "anti_slop_passed" => Ok(disk_not_run(not_run, gate_name, "lint-results.md")),
        "independent_review_passed" => {
            Ok(disk_not_run(not_run, gate_name, "independent-review.md"))
        }
        "independent_review" => independent_review(ctx, not_run),
        other => Ok((
            false,
            format!(
                "{other}: unrecognised gate \u{2014} close_gates.run_gate_check has no check by \
                 that name, so it cannot be evaluated. Known gates: {}. Correct the name on the \
                 work order type, implement the gate, or close with --force (which is recorded \
                 as a bypass).",
                KNOWN_GATES.join(", ")
            ),
        )),
    }
}

/// The `design_brief_locked` gate, with `brief_currency.currency_failure`.
pub(crate) fn design_brief_locked(ctx: &Ctx<'_>) -> Result<(bool, String)> {
    let conn = ctx.conn;
    let project = ctx.project_id;
    let primary = conn
        .query_row(
            "SELECT 1 FROM business_design_briefs WHERE project_id = ?1 \
             AND brief_id = (SELECT brief_id FROM business_design_briefs \
               WHERE project_id = ?1 ORDER BY created_at DESC LIMIT 1) \
             AND status = 'locked'",
            [project],
            |r| r.get::<_, i64>(0),
        )
        .optional();
    let found = match primary {
        Ok(row) => row.is_some(),
        Err(e) if is_operational(&e) => {
            let fallback = conn
                .query_row(
                    "SELECT 1 FROM ds_documents WHERE doc_type = 'design_brief' \
                     AND project_id = ? LIMIT 1",
                    [project],
                    |r| r.get::<_, i64>(0),
                )
                .optional();
            match fallback {
                Ok(row) => row.is_some(),
                Err(e) if is_operational(&e) => false,
                Err(e) => return Err(e.into()),
            }
        }
        Err(e) => return Err(e.into()),
    };
    if !found {
        return Ok((
            false,
            "design_brief_locked: no locked design brief found for this project".into(),
        ));
    }
    if let Some(stale) = brief_currency_failure(ctx)? {
        return Ok((false, format!("design_brief_locked: {stale}")));
    }
    Ok((true, String::new()))
}

/// `brief_currency.currency_failure`: the reason a locked brief is stale, else `None`. Fails
/// open (no failure) whenever the bookkeeping cannot be read.
fn brief_currency_failure(ctx: &Ctx<'_>) -> Result<Option<String>> {
    let conn = ctx.conn;
    let row = conn
        .query_row(
            "SELECT brief_id, updated_at, created_at, status FROM business_design_briefs \
             WHERE project_id = ? ORDER BY created_at DESC LIMIT 1",
            [ctx.project_id],
            |r| {
                Ok((
                    r.get::<_, Sql>(1)?,
                    r.get::<_, Sql>(2)?,
                    r.get::<_, Sql>(3)?,
                ))
            },
        )
        .optional();
    let Ok(Some((updated_at, created_at, status))) = row else {
        return Ok(None);
    };
    if status != Sql::Text("locked".into()) {
        return Ok(None);
    }
    let locked_at = if sql_truthy(&updated_at) {
        updated_at
    } else {
        created_at
    };
    let Sql::Text(locked_at) = locked_at else {
        return Ok(None);
    };
    if locked_at.is_empty() {
        return Ok(None);
    }
    let mut effective = locked_at;
    if let Some(reviewed) = reviewed_no_change(conn, ctx.project_id) {
        if reviewed > effective {
            effective = reviewed;
        }
    }
    let marks = vec!["?"; ctx.staling_types.len()].join(",");
    let sql = format!(
        "SELECT work_order_id, title, closed_at FROM business_work_orders \
         WHERE project_id = ? AND status = 'closed' AND work_order_type IN ({marks}) \
         AND closed_at IS NOT NULL AND closed_at > ? ORDER BY closed_at DESC LIMIT 10"
    );
    let mut binds: Vec<Sql> = vec![ctx.project_id.clone()];
    binds.extend(ctx.staling_types.iter().map(|t| Sql::Text(t.clone())));
    binds.push(Sql::Text(effective.clone()));
    let moved: rusqlite::Result<Vec<(Sql, Sql)>> = (|| {
        let mut stmt = conn.prepare(&sql)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(binds.iter()), |r| {
            Ok((r.get::<_, Sql>(1)?, r.get::<_, Sql>(2)?))
        })?;
        rows.collect()
    })();
    let Ok(moved) = moved else {
        return Ok(None);
    };
    let Some((newest_title, newest_closed)) = moved.first() else {
        return Ok(None);
    };
    Ok(Some(format!(
        "{} UI-class work order(s) closed after the brief became effective ({effective}); \
         newest: {} at {}. The brief proves existence but not currency \u{2014} re-lock it (ds \
         design-brief lock), or declare reviewed-no-change if the design language genuinely \
         still holds. Only {} work stales a brief; a brief is project-scoped, so one current \
         brief satisfies every UI work order in it.",
        moved.len(),
        sql_repr(newest_title)?,
        sql_str(newest_closed)?,
        ctx.staling_types.join(", ")
    )))
}

/// `_read_rnc`: the `reviewed_at` of a reviewed-no-change declaration, when readable.
fn reviewed_no_change(conn: &Connection, project_id: &Sql) -> Option<String> {
    let key = format!(
        "runtime.brief_reviewed_no_change.{}",
        sql_str(project_id).ok()?
    );
    let raw: String = conn
        .query_row("SELECT value FROM ds_config WHERE key = ?", [key], |r| {
            r.get(0)
        })
        .optional()
        .ok()??;
    let parsed = pyjson::loads(&raw).ok()?;
    parsed.get("reviewed_at")?.as_str().map(str::to_string)
}

fn independent_review(ctx: &Ctx<'_>, not_run: &mut Vec<String>) -> Result<(bool, String)> {
    let (conn, wo) = (ctx.conn, ctx.work_order_id);
    let gate = "independent_review";
    let Some((raw, envelope)) = artifact_or_not_run(conn, wo, "review_verdict", not_run, gate)?
    else {
        return Ok((true, String::new()));
    };
    if !envelope_has_generator(&envelope) {
        return Ok((
            false,
            format!(
                "independent_review: verdict lacks a provenance envelope (hand-written or \
                 pre-provenance) \u{2014} re-run: ds work-order verify {wo}"
            ),
        ));
    }
    provenance_staleness_preview(&envelope, not_run)?;
    judge_verdict(&raw, wo)
}

/// The part of `run_gate_check("independent_review")` after the envelope and staleness
/// checks: parse the stored text and say what the verdict amounts to. Shared by the preview
/// and the executing gate (`close_review`).
pub(crate) fn judge_verdict(raw: &str, wo: &str) -> Result<(bool, String)> {
    let verdict = match pyjson::loads(raw) {
        Ok(v) => v,
        Err(LoadError::Decode(e)) => {
            return Ok((
                false,
                format!("independent_review: review-verdict.json is not valid JSON: {e}"),
            ))
        }
        Err(other) => return unsupported(other.to_string()),
    };
    if !verdict.is_dict() {
        return unsupported(
            "the stored verdict is not a JSON object (Python raises AttributeError)",
        );
    }
    review_verdict_reason(&verdict, wo)
}

/// `not verdict_envelope or not verdict_envelope.get("generator")`, negated: does the stored
/// envelope name a generator? A verdict without one is hand-written or pre-provenance.
pub(crate) fn envelope_has_generator(envelope: &Option<PyJson>) -> bool {
    envelope
        .as_ref()
        .is_some_and(|e| e.truthy() && e.get("generator").is_some_and(PyJson::truthy))
}

/// Everything `independent_review` says about a loaded verdict.
fn review_verdict_reason(verdict: &PyJson, wo: &str) -> Result<(bool, String)> {
    if verdict.get("passed").is_some_and(PyJson::truthy) {
        return Ok((true, String::new()));
    }
    if verdict.get("unreviewable").is_some_and(PyJson::truthy) {
        let inner = match verdict.get("unreviewable_reason") {
            Some(r) if r.truthy() => r.py_str(),
            _ => "no commit evidence found; review manually or ensure commits carry the WO id / \
                  Work-Order: trailer"
                .to_string(),
        };
        return Ok((
            false,
            format!("independent_review: unreviewable \u{2014} {inner}"),
        ));
    }
    let gap_ids = gap_work_order_ids(verdict)?;
    let gap_msg = if gap_ids.is_empty() {
        String::new()
    } else {
        format!(" Gap WOs: {}", gap_ids.join(", "))
    };
    let (summary, reasons) = verdict_evidence(verdict)?;
    let scores = verdict_score_line(verdict);
    if summary.is_empty() && reasons.is_empty() {
        return Ok((
            false,
            format!(
                "independent_review: UNREVIEWABLE \u{2014} the stored verdict says passed=False \
                 but carries no summary and no failure reasons, which is an incomplete record \
                 rather than a review that failed (a verify killed mid-write leaves exactly \
                 this). Re-run: ds work-order verify {wo}"
            ),
        ));
    }
    let score_msg = if scores.is_empty() {
        String::new()
    } else {
        format!(" [{scores}]")
    };
    let first = reasons.iter().find(|f| {
        f.get("detail").is_some_and(PyJson::truthy) || f.get("rule").is_some_and(PyJson::truthy)
    });
    let mut objection = String::new();
    if let Some(first) = first {
        let where_: Vec<String> = ["file", "line"]
            .iter()
            .filter_map(|k| first.get(k).filter(|v| v.truthy()).map(PyJson::py_str))
            .collect();
        let where_ = where_.join(":");
        let detail_src = match first.get("detail") {
            Some(d) if d.truthy() => d.py_str(),
            _ => match first.get("rule") {
                Some(r) if r.truthy() => r.py_str(),
                _ => String::new(),
            },
        };
        let detail = pytext::strip(&detail_src).to_string();
        if !detail.is_empty() {
            let at = if where_.is_empty() {
                String::new()
            } else {
                format!(" ({where_})")
            };
            objection = format!(" First objection{at}: {}", head(&detail, 300));
        }
    }
    let shown = if summary.is_empty() {
        "no summary".to_string()
    } else {
        summary
    };
    Ok((
        false,
        format!(
            "independent_review: review failed{score_msg} \u{2014} {shown}.{objection}{gap_msg}{}",
            verdict_execution_note(verdict)
        ),
    ))
}

/// `[w.get("work_order_id", "") for w in verdict.get("spawned_work_orders", [])]`, joined.
fn gap_work_order_ids(verdict: &PyJson) -> Result<Vec<String>> {
    let Some(spawned) = verdict.get("spawned_work_orders") else {
        return Ok(Vec::new());
    };
    match spawned {
        PyJson::List(items) => items
            .iter()
            .map(|w| {
                if !w.is_dict() {
                    return unsupported("a spawned work order that is not an object");
                }
                match w.get("work_order_id") {
                    None => Ok(String::new()),
                    Some(PyJson::Str(s)) => Ok(s.clone()),
                    Some(_) => unsupported("a spawned work_order_id that is not a string"),
                }
            })
            .collect(),
        PyJson::Str(s) if s.is_empty() => Ok(Vec::new()),
        PyJson::Dict(d) if d.is_empty() => Ok(Vec::new()),
        _ => unsupported("spawned_work_orders is not a list (Python raises on iterating it)"),
    }
}

const VERDICT_ROLES: [&str; 4] = ["completion", "correctness", "quality", "falsification"];

/// `float(x)` for a JSON number or bool, else `None` (`isinstance(x, (int, float))`).
fn as_number(v: Option<&PyJson>) -> Option<f64> {
    match v? {
        PyJson::Int(digits) => digits.parse().ok(),
        PyJson::Float(f) => Some(*f),
        PyJson::Bool(b) => Some(f64::from(u8::from(*b))),
        _ => None,
    }
}

/// `verdict_score_line`.
fn verdict_score_line(verdict: &PyJson) -> String {
    let Some(scores) = verdict.get("scores").filter(|s| s.is_dict()) else {
        return String::new();
    };
    let mut parts: Vec<(&str, f64)> = VERDICT_ROLES
        .iter()
        .filter_map(|role| as_number(scores.get(&format!("{role}_score"))).map(|v| (*role, v)))
        .collect();
    if parts.is_empty() {
        return String::new();
    }
    parts.sort_by(|a, b| a.1.partial_cmp(&b.1).unwrap_or(std::cmp::Ordering::Equal));
    let ranked: Vec<String> = parts
        .iter()
        .map(|(role, v)| format!("{role} {}", pytext::format_2f(*v)))
        .collect();
    let ranked = ranked.join(", ");
    match as_number(scores.get("composite_score")) {
        Some(c) => format!("{ranked} (composite {})", pytext::format_2f(c)),
        None => ranked,
    }
}

/// `(x.get(key) or "").strip()` where a truthy non-string is an `AttributeError`.
fn stripped_text(part: &PyJson, key: &str) -> Result<String> {
    match part.get(key) {
        None => Ok(String::new()),
        Some(v) if !v.truthy() => Ok(String::new()),
        Some(PyJson::Str(s)) => Ok(pytext::strip(s).to_string()),
        Some(_) => unsupported(format!(
            "`{key}` is not a string (Python raises on .strip())"
        )),
    }
}

/// `verdict_evidence`: `(summary, findings)`.
pub(crate) fn verdict_evidence(verdict: &PyJson) -> Result<(String, Vec<PyJson>)> {
    let mut summary = stripped_text(verdict, "summary")?;
    if summary.is_empty() {
        let scores = verdict.get("scores").filter(|s| s.is_dict());
        let rank = |role: &str| -> f64 {
            scores
                .and_then(|s| as_number(s.get(&format!("{role}_score"))))
                .unwrap_or(1.0)
        };
        let mut order: Vec<&str> = VERDICT_ROLES.to_vec();
        order.sort_by(|a, b| {
            rank(a)
                .partial_cmp(&rank(b))
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        for section in order {
            if let Some(part) = verdict.get(section).filter(|p| p.is_dict()) {
                if !stripped_text(part, "summary")?.is_empty() {
                    summary =
                        pytext::strip(&part.get("summary").map(PyJson::py_str).unwrap_or_default())
                            .to_string();
                    break;
                }
            }
        }
    }
    let mut findings = Vec::new();
    for key in ["failure_reasons", "gaps", "spawned_work_orders"] {
        if let Some(PyJson::List(items)) = verdict.get(key) {
            findings.extend(items.iter().cloned());
        }
    }
    for role in VERDICT_ROLES {
        if let Some(part) = verdict.get(role).filter(|p| p.is_dict()) {
            if let Some(PyJson::List(items)) = part.get("violations") {
                findings.extend(items.iter().cloned());
            }
        }
    }
    Ok((summary, findings))
}

/// `verdict_execution_note`.
fn verdict_execution_note(verdict: &PyJson) -> String {
    let Some(exec) = verdict.get("test_execution").filter(|e| e.is_dict()) else {
        return String::new();
    };
    let registered = match exec.get("registered") {
        Some(PyJson::Int(d)) if !d.starts_with('-') && PyJson::Int(d.clone()).truthy() => d.clone(),
        Some(PyJson::Bool(true)) => "True".to_string(),
        _ => return String::new(),
    };
    if exec.get("basis").and_then(PyJson::as_str) == Some("executed") {
        return String::new();
    }
    let mut first = String::new();
    if let Some(PyJson::List(items)) = exec.get("unexecuted") {
        if let Some(entry) = items.first() {
            let reason = match entry.get("reason") {
                Some(r) if r.truthy() => pytext::strip(&r.py_str()).to_string(),
                _ => String::new(),
            };
            if !reason.is_empty() {
                first = format!(" First: {}", head(&reason, 160));
            }
        }
    }
    let executed = exec
        .get("executed")
        .map(PyJson::py_str)
        .unwrap_or_else(|| "0".into());
    format!(
        " CHECKS NOT EXECUTED: {registered} TEST-CHECK(s) are registered and {executed} ran, so \
         this verdict rests on reading rather than execution and its pass/fail for those \
         criteria is unverified.{first}"
    )
}

// ---------------------------------------------------------------------------------------
// executable_ac, previewed
// ---------------------------------------------------------------------------------------

/// `carried_task_ids`: task ids this work order recorded as carried elsewhere. Any failure
/// to read the record exempts nothing, as the callers' `except Exception` does.
pub fn carried_task_ids(conn: &Connection, work_order_id: &str) -> HashSet<String> {
    let Ok(Some(raw)) = get_wo_artifact(conn, work_order_id, "report", "carry_over") else {
        return HashSet::new();
    };
    let Ok(payload) = pyjson::loads(&raw) else {
        return HashSet::new();
    };
    let moved = payload
        .get("moved")
        .cloned()
        .unwrap_or(PyJson::List(Vec::new()));
    let PyJson::List(entries) = moved else {
        return HashSet::new();
    };
    let mut ids = HashSet::new();
    for entry in &entries {
        match entry.get("from_task_id") {
            Some(v) if v.truthy() => match v {
                PyJson::Str(s) => {
                    ids.insert(s.clone());
                }
                // An unhashable id makes the set comprehension raise, which empties the set.
                PyJson::List(_) | PyJson::Dict(_) => return HashSet::new(),
                _ => {}
            },
            _ => {}
        }
    }
    ids
}

/// `_is_operator_attested`.
pub fn is_operator_attested(conn: &Connection, work_order_id: &str) -> Result<bool> {
    let Some(raw) = get_wo_artifact(conn, work_order_id, "review_verdict", "")? else {
        return Ok(false);
    };
    let verdict = match pyjson::loads(&raw) {
        Ok(v) => v,
        Err(LoadError::Decode(_)) => return Ok(false),
        Err(other) => return unsupported(other.to_string()),
    };
    if !verdict.is_dict() {
        return unsupported(
            "the stored verdict is not a JSON object (Python raises AttributeError)",
        );
    }
    Ok(verdict.get("passed").is_some_and(PyJson::truthy)
        && verdict.get("certification_basis").and_then(PyJson::as_str) == Some("operator_attested"))
}

/// `_run_ac_gate(run_checks=False)`: `(failures, not_run)`.
fn preview_ac_gate(conn: &Connection, work_order_id: &str) -> Result<(Vec<String>, Vec<String>)> {
    let mut tasks = read_wo_tasks(conn, work_order_id)?;
    let carried = carried_task_ids(conn, work_order_id);
    if !carried.is_empty() {
        tasks.retain(|t| !matches!(&t.task_id, Sql::Text(id) if carried.contains(id)));
    }
    let all_checks = preview_checks(&tasks)?;
    let mut notes = Vec::new();
    if all_checks.is_empty() {
        if is_operator_attested(conn, work_order_id)? {
            return Ok((Vec::new(), notes));
        }
        return Ok((
            vec![
                "executable_ac: no executable checks (SQL-CHECK / TEST-CHECK) found across all \
                 tasks \u{2014} at least one is required to close without force=True (or attest \
                 the WO if its deliverable is operator-local and has no code to check)"
                    .to_string(),
            ],
            notes,
        ));
    }
    let unrun: Vec<&Check> = all_checks.iter().filter(|c| c.not_run).collect();
    if !unrun.is_empty() {
        let mut by_kind: Vec<(String, usize)> = Vec::new();
        for c in &unrun {
            match by_kind.iter_mut().find(|(k, _)| *k == c.kind) {
                Some(slot) => slot.1 += 1,
                None => by_kind.push((c.kind.clone(), 1)),
            }
        }
        by_kind.sort();
        let counts: Vec<String> = by_kind.iter().map(|(k, n)| format!("{n} {k}")).collect();
        let first: Vec<String> = unrun
            .iter()
            .take(3)
            .map(|c| pytext::repr_str(&c.expr))
            .collect();
        let more = if unrun.len() > 3 {
            format!("; ...and {} more", unrun.len() - 3)
        } else {
            String::new()
        };
        notes.push(format!(
            "executable_ac: {} not run -- a non-executing preview starts no subprocess, sends \
             no request and evaluates no authored query ({}{more})",
            counts.join(", "),
            first.join("; ")
        ));
    }
    let failed: Vec<&Check> = all_checks
        .iter()
        .filter(|c| c.passed != Some(true) && !c.not_run)
        .collect();
    let mut reasons = Vec::new();
    for c in failed.iter().take(5) {
        let err = c
            .error
            .clone()
            .filter(|e| !e.is_empty())
            .unwrap_or_else(|| "check returned falsy".into());
        reasons.push(format!(
            "executable_ac: {} {} FAILED \u{2014} {err}",
            c.kind,
            pytext::repr_str(&c.expr)
        ));
    }
    if failed.len() > 5 {
        reasons.push(format!(
            "executable_ac: \u{2026}and {} more failed check(s)",
            failed.len() - 5
        ));
    }
    Ok((reasons, notes))
}

// ---------------------------------------------------------------------------------------
// change_impact_affirmed, structural_invariants, tasks_done
// ---------------------------------------------------------------------------------------

/// `check_change_impact_affirmed`.
pub fn check_change_impact_affirmed(conn: &Connection, work_order_id: &str) -> Result<Vec<String>> {
    let created = wo_created_at(conn, work_order_id)?;
    let grandfathered = match &created {
        None => true,
        Some(c) => head(c, 10).as_str() < IMPACT_AFFIRM_ENFORCED_AFTER,
    };
    if grandfathered {
        return Ok(Vec::new());
    }
    if get_wo_artifact(conn, work_order_id, "impact_affirmation", "")?.is_none() {
        return Ok(vec![
            "change_impact_affirmed: no impact affirmation recorded \u{2014} run `ds work-order \
             affirm-impact <id>` to affirm the change's impact classes \
             (auth/contract/migration/changelog; see CLAUDE.md Code History & Impact Guardrail)"
                .to_string(),
        ]);
    }
    Ok(Vec::new())
}

const MIN_TASKS_PER_WORK_ORDER: i64 = 2;
const MIN_WORK_ORDERS_PER_MILESTONE: i64 = 2;

/// `structural_invariants.Violation`: which invariant, what was found, what it needs, and the
/// sentence said about it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Violation {
    pub scope: &'static str,
    pub found: i64,
    pub required: i64,
    pub message: String,
}

/// A broken structural invariant: `structural_invariants.Violation.message`.
pub fn structure_violations(conn: &Connection, work_order_id: &str) -> Result<Vec<String>> {
    Ok(check_structure(conn, work_order_id)?
        .into_iter()
        .map(|v| v.message)
        .collect())
}

/// `structural_invariants.check_structure`: the invariants this work order breaks.
pub fn check_structure(conn: &Connection, work_order_id: &str) -> Result<Vec<Violation>> {
    let unevaluated = |e: &rusqlite::Error| -> Vec<Violation> {
        vec![Violation {
            scope: "unevaluated",
            found: -1,
            required: -1,
            message: format!(
                "The structural invariants could not be evaluated: {}: {}. This BLOCKS rather \
                 than passes \u{2014} a gate that cannot read its data has not found the work \
                 order clean, it has found nothing. If this database predates the \
                 business_tasks table, record why this work order is exempt with \
                 --accept-structure.",
                py_exception_class(e),
                py_message(e)
            ),
        }]
    };
    // `_authority_created`: did a work_order.created canonical event name it? Unreadable
    // (no table, malformed trace) is "do not judge".
    let created = conn
        .query_row(
            "SELECT 1 FROM business_canonical_events WHERE event_type = 'work_order.created' \
             AND json_extract(trace, '$.work_order_id') = ? LIMIT 1",
            [work_order_id],
            |r| r.get::<_, i64>(0),
        )
        .optional();
    if !matches!(created, Ok(Some(_))) {
        return Ok(Vec::new());
    }
    let bad_milestone = std::cell::Cell::new(false);
    let inner = || -> rusqlite::Result<Vec<Violation>> {
        let mut out = Vec::new();
        let Some(milestone_id) = conn
            .query_row(
                "SELECT milestone_id FROM business_work_orders WHERE work_order_id = ?",
                [work_order_id],
                |r| r.get::<_, Sql>(0),
            )
            .optional()?
        else {
            return Ok(out);
        };
        let tasks: i64 = conn.query_row(
            "SELECT COUNT(*) FROM business_tasks WHERE work_order_id = ?",
            [work_order_id],
            |r| r.get(0),
        )?;
        if tasks < MIN_TASKS_PER_WORK_ORDER {
            out.push(Violation {
                scope: "work_order",
                found: tasks,
                required: MIN_TASKS_PER_WORK_ORDER,
                message: format!(
                    "This work order carries {tasks} task(s); a work order carries at least \
                     {MIN_TASKS_PER_WORK_ORDER}. A single-task work order is a task wearing \
                     the wrong label: it closes on one check and gets almost no verification. \
                     Add tasks with `ds work-order add-task {work_order_id} --title ... \
                     --acceptance TEST-CHECK:...`, or split the work order."
                ),
            });
        }
        if sql_truthy(&milestone_id) {
            let siblings: i64 = conn.query_row(
                "SELECT COUNT(*) FROM business_work_orders WHERE milestone_id = ?",
                [&milestone_id],
                |r| r.get(0),
            )?;
            if siblings < MIN_WORK_ORDERS_PER_MILESTONE {
                // A non-text milestone id would be sliced by Python as it is; keep to text.
                let Sql::Text(mid) = &milestone_id else {
                    bad_milestone.set(true);
                    return Ok(out);
                };
                out.push(Violation {
                    scope: "milestone",
                    found: siblings,
                    required: MIN_WORK_ORDERS_PER_MILESTONE,
                    message: format!(
                        "Milestone {} carries {siblings} work order(s); a milestone carries at \
                         least {MIN_WORK_ORDERS_PER_MILESTONE}. A one-work-order milestone is a \
                         work order with extra ceremony -- it cannot sequence anything and its \
                         close gates grade a single diff twice. Add work orders with `ds \
                         work-order create <project_id> --milestone {mid} --title ...`, or fold \
                         this work into a milestone that has siblings.",
                        head(mid, 8)
                    ),
                });
            }
        }
        Ok(out)
    };
    match inner() {
        Ok(_) if bad_milestone.get() => unsupported("a milestone_id that is not text"),
        Ok(v) => Ok(v),
        Err(e) => Ok(unevaluated(&e)),
    }
}

/// `structural_invariants.render(violations, work_order_id, refusing=False)`: said at start,
/// where the violations are reported and the start goes ahead.
pub fn render_structure_warning(messages: &[String]) -> String {
    let body = messages
        .iter()
        .map(|m| format!("  - {m}"))
        .collect::<Vec<_>>()
        .join("\n\n");
    format!(
        "{} structural invariant(s) are not met yet:\n\n{body}\n\nThis does not block the \
         start \u{2014} a work order is often decomposed into tasks immediately after \
         starting. It DOES block the close, so satisfy it while that is still the natural \
         next thing to do.",
        messages.len()
    )
}

/// `structural_invariants.render(violations, work_order_id)` (the refusing voice).
fn render_structure(messages: &[String], work_order_id: &str) -> String {
    let body = messages
        .iter()
        .map(|m| format!("  - {m}"))
        .collect::<Vec<_>>()
        .join("\n\n");
    format!(
        "structural_invariants: {} invariant(s) not met:\n\n{body}\n\nIf this work order is \
         correctly sized despite that, record why:\n  ds work-order close {work_order_id} \
         --accept-structure \"<reason>\"\nThe reason is stored on the work order, so the \
         exception is something a later reader can find and weigh. `--force` is not the \
         answer: it bypasses every gate at once and records no reasoning about this one.",
        messages.len()
    )
}

/// `_check_tasks_done`: the tasks that are neither done nor cancelled, unless a carry-over
/// record moved them elsewhere. This gate is part of `close`, not of the preview.
pub fn check_tasks_done(conn: &Connection, work_order_id: &str) -> Result<Vec<String>> {
    let carried = carried_task_ids(conn, work_order_id);
    let mut stmt = conn.prepare(
        "SELECT title, status, task_id FROM business_tasks WHERE work_order_id = ? \
         AND status NOT IN ('complete', 'cancelled') ORDER BY created_at ASC",
    )?;
    let rows = stmt.query_map([work_order_id], |r| {
        Ok((
            r.get::<_, Sql>(0)?,
            r.get::<_, Sql>(1)?,
            r.get::<_, Sql>(2)?,
        ))
    })?;
    let mut incomplete = Vec::new();
    for row in rows {
        let (title, status, task_id) = row?;
        if !matches!(&task_id, Sql::Text(id) if carried.contains(id)) {
            incomplete.push((title, status));
        }
    }
    if incomplete.is_empty() {
        return Ok(Vec::new());
    }
    let n = incomplete.len();
    let preview: Result<Vec<String>> = incomplete
        .iter()
        .take(3)
        .map(|(t, s)| Ok(format!("{} [{}]", sql_repr(t)?, sql_str(s)?)))
        .collect();
    let more = if n > 3 {
        format!("; \u{2026}and {} more", n - 3)
    } else {
        String::new()
    };
    Ok(vec![format!(
        "tasks_done: {n} task(s) not marked done \u{2014} {}{more}",
        preview?.join("; ")
    )])
}

// ---------------------------------------------------------------------------------------
// The preview
// ---------------------------------------------------------------------------------------

/// `read_delivery_boundary(...).get("checkout_bound")`, truthy: the work order is bound to a
/// checkout. Unreadable is "not bound", as in Python.
fn checkout_bound(conn: &Connection, work_order_id: &str) -> bool {
    let Ok((Some(raw), _)) =
        get_wo_artifact_envelope(conn, work_order_id, "report", "delivery_boundary")
    else {
        return false;
    };
    match pyjson::loads(&raw) {
        Ok(b) => b.get("checkout_bound").is_some_and(PyJson::truthy),
        Err(_) => false,
    }
}

/// What `_lookup_work_order_and_gates` reads: the work-order row as stored (id, title, status,
/// type, project, milestone, originating symptom) and the pre/post gate columns of its type.
pub struct WoMeta {
    pub row: Vec<Sql>,
    pub pre_gate: Sql,
    pub post_gate: Sql,
}

/// `_lookup_work_order_and_gates`: `None` for an unknown work order.
pub fn lookup_work_order_and_gates(
    conn: &Connection,
    work_order_id: &str,
) -> Result<Option<WoMeta>> {
    let wo_row = conn
        .query_row(
            "SELECT work_order_id, title, status, work_order_type, project_id, milestone_id, \
             originating_symptom FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| {
                (0..7)
                    .map(|i| r.get::<_, Sql>(i))
                    .collect::<rusqlite::Result<Vec<Sql>>>()
            },
        )
        .optional()?;
    let Some(row) = wo_row else {
        return Ok(None);
    };
    let (mut pre_gate, mut post_gate) = (Sql::Null, Sql::Null);
    if sql_truthy(&row[3]) {
        let type_row = conn
            .query_row(
                "SELECT pre_build_gate, build_executor, post_build_gate \
                 FROM business_work_order_types WHERE type_id = ?",
                [&row[3]],
                |r| Ok((r.get::<_, Sql>(0)?, r.get::<_, Sql>(2)?)),
            )
            .optional()?;
        if let Some((pre, post)) = type_row {
            pre_gate = pre;
            post_gate = post;
        }
    }
    Ok(Some(WoMeta {
        row,
        pre_gate,
        post_gate,
    }))
}

/// The `structural_invariants` gate: the rendered violation, unless a recorded exception
/// (the `operator_decision` artifact `structure_exception`) accepts it.
pub fn structure_failure(conn: &Connection, work_order_id: &str) -> Result<Option<String>> {
    let structure = structure_violations(conn, work_order_id)?;
    let excepted = !structure.is_empty()
        && get_wo_artifact(
            conn,
            work_order_id,
            "operator_decision",
            "structure_exception",
        )?
        .is_some_and(|reason| !reason.is_empty());
    Ok(if !structure.is_empty() && !excepted {
        Some(render_structure(&structure, work_order_id))
    } else {
        None
    })
}

/// `check_close_gates(run_checks=False, read_planning_dir=False)`.
///
/// `conn` should be a read-only connection to the authority. The result is the dict Python
/// returns, as JSON with its keys in the same order: `{"ok": false, "error": ...}` for an
/// unknown work order, else the work-order metadata followed by `checks_run`, `gates`,
/// `gate_failures`, `gates_not_run`, `overall` and `gates_pass`.
pub fn preview_close_gates(
    conn: &Connection,
    work_order_id: &str,
    opts: &PreviewOptions,
) -> Result<Value> {
    let Some(WoMeta {
        row: wo_row,
        pre_gate,
        post_gate,
    }) = lookup_work_order_and_gates(conn, work_order_id)?
    else {
        return Ok(json!({"ok": false, "error": format!("Work order not found: {work_order_id}")}));
    };
    let project_id = &wo_row[4];

    let ctx = Ctx {
        conn,
        work_order_id,
        project_id,
        staling_types: &opts.staling_types,
    };
    let mut outcomes: Vec<GateOutcome> = Vec::new();
    for raw_gate in [&pre_gate, &post_gate] {
        let names = match raw_gate {
            Sql::Null => String::new(),
            Sql::Text(t) => t.clone(),
            _ => return unsupported("a gate column that is not text"),
        };
        for gate_name in names.split('|') {
            if gate_name.is_empty() {
                continue;
            }
            let mut notes = Vec::new();
            let (passed, reason) = run_gate_check(&ctx, gate_name, &mut notes)?;
            outcomes.push(gate_outcome(
                gate_name,
                if passed { Vec::new() } else { vec![reason] },
                notes,
            ));
        }
    }
    let (ac_failures, ac_notes) = preview_ac_gate(conn, work_order_id)?;
    outcomes.push(gate_outcome("executable_ac", ac_failures, ac_notes));
    outcomes.push(gate_outcome(
        "change_impact_affirmed",
        check_change_impact_affirmed(conn, work_order_id)?,
        Vec::new(),
    ));
    outcomes.push(gate_outcome(
        "structural_invariants",
        structure_failure(conn, work_order_id)?
            .into_iter()
            .collect(),
        Vec::new(),
    ));
    let status = match &wo_row[2] {
        Sql::Text(s) => Some(s.as_str()),
        Sql::Null => None,
        _ => return unsupported("a work-order status that is not text"),
    };
    outcomes.push(gate_outcome(
        "phase",
        transition_refusal(work_order_id, status, "closed")
            .into_iter()
            .collect(),
        Vec::new(),
    ));
    if checkout_bound(conn, work_order_id) {
        outcomes.push(gate_outcome(
            "checkout_binding",
            Vec::new(),
            vec!["bound checkout requires an executing Git validation before close".to_string()],
        ));
    }

    let failures: Vec<String> = outcomes.iter().flat_map(|o| o.failures.clone()).collect();
    let any_not_run = outcomes.iter().any(|o| !o.not_run.is_empty());
    let overall = if !failures.is_empty() {
        GATE_FAIL
    } else if any_not_run {
        GATE_NOT_RUN
    } else {
        GATE_PASS
    };

    let mut meta = Map::new();
    meta.insert("ok".into(), json!(true));
    for (key, v) in [
        ("work_order_id", &wo_row[0]),
        ("title", &wo_row[1]),
        ("wo_status", &wo_row[2]),
        ("type_id", &wo_row[3]),
        ("project_id", &wo_row[4]),
        ("milestone_id", &wo_row[5]),
    ] {
        meta.insert(key.into(), sql_json(v)?);
    }
    meta.insert("pre_gate".into(), sql_json(&pre_gate)?);
    meta.insert("post_gate".into(), sql_json(&post_gate)?);
    meta.insert("originating_symptom".into(), sql_json(&wo_row[6])?);
    meta.insert("checks_run".into(), json!(false));
    meta.insert(
        "gates".into(),
        Value::Array(outcomes.iter().map(GateOutcome::to_json).collect()),
    );
    meta.insert("gate_failures".into(), json!(failures));
    meta.insert(
        "gates_not_run".into(),
        json!(outcomes
            .iter()
            .filter(|o| !o.not_run.is_empty())
            .map(|o| o.gate.clone())
            .collect::<Vec<_>>()),
    );
    meta.insert("overall".into(), json!(overall));
    meta.insert("gates_pass".into(), json!(overall == GATE_PASS));
    Ok(Value::Object(meta))
}
