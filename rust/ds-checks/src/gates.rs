//! The two close gates that execute checks, over what the executor reported:
//! `executable_ac` (`close_gates._run_ac_gate(run_checks=True)`) and `all_tests_pass`
//! (`close_gates.run_gate_check("all_tests_pass", run_checks=True)`).
//!
//! The wording is Python's. `all_tests_pass` ends an "UNVERIFIED" reason with
//! `_delivered_state_hint`, which names the commit the work order began at and the commit the
//! checkout is at (`git rev-parse HEAD`, 10 s limit) or says no delivery boundary was recorded.

use std::path::Path;
use std::process::Command;
use std::time::Duration;

use ds_authority::artifacts::get_wo_artifact_envelope;
use ds_authority::close_gates::{carried_task_ids, is_operator_attested, read_wo_tasks, Task};
use ds_authority::pyjson::{self, PyJson};
use ds_authority::pytext;
use ds_authority::Result;
use rusqlite::types::Value as Sql;
use rusqlite::Connection;
use serde_json::Value;

use crate::executor::{run_executable_checks, Check, Options, Results};

fn all_checks(results: &Results) -> Vec<&Check> {
    results.iter().flat_map(|(_, c)| c.iter()).collect()
}

fn str_of<'a>(check: &'a Check, key: &str) -> &'a str {
    check.get(key).and_then(Value::as_str).unwrap_or("")
}

fn truthy(check: &Check, key: &str) -> bool {
    match check.get(key) {
        Some(Value::Bool(b)) => *b,
        Some(Value::Null) | None => false,
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
        Some(_) => true,
    }
}

/// How `executable_ac` came out.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AcOutcome {
    /// The failure reasons (`_run_ac_gate`'s return value).
    pub failures: Vec<String>,
    /// `stats["test_checks_executed"]`: TEST-CHECKs that actually ran.
    pub test_checks_executed: usize,
}

/// `_run_ac_gate(conn, work_order_id=, db_path=, run_checks=True)`, with the project root given
/// where Python resolves it from the project's record.
pub fn executable_ac(
    conn: &Connection,
    work_order_id: &str,
    db_path: &Path,
    project_root: Option<&Path>,
    opts: &Options,
) -> Result<AcOutcome> {
    executable_ac_observed(
        conn,
        work_order_id,
        db_path,
        project_root,
        opts,
        &mut |_| {},
    )
}

/// [`executable_ac`], telling `observe` about every check that ran, in the order Python emits
/// its `validation.result_recorded` telemetry for them (after all of them have run, one per
/// check, a task title counted once).
pub fn executable_ac_observed(
    conn: &Connection,
    work_order_id: &str,
    db_path: &Path,
    project_root: Option<&Path>,
    opts: &Options,
    observe: &mut dyn FnMut(&Check),
) -> Result<AcOutcome> {
    let mut tasks: Vec<Task> = read_wo_tasks(conn, work_order_id)?;
    let carried = carried_task_ids(conn, work_order_id);
    if !carried.is_empty() {
        tasks.retain(|t| !matches!(&t.task_id, Sql::Text(id) if carried.contains(id)));
    }
    let results = run_executable_checks(&tasks, db_path, project_root, opts);
    let checks = all_checks(&results);
    checks.iter().for_each(|c| observe(c));
    let executed = checks
        .iter()
        .filter(|c| str_of(c, "kind") == "TEST-CHECK" && truthy(c, "executed"))
        .count();

    if checks.is_empty() {
        let failures = if is_operator_attested(conn, work_order_id)? {
            Vec::new()
        } else {
            vec![
                "executable_ac: no executable checks (SQL-CHECK / TEST-CHECK) found across all \
                 tasks \u{2014} at least one is required to close without force=True (or attest \
                 the WO if its deliverable is operator-local and has no code to check)"
                    .to_string(),
            ]
        };
        return Ok(AcOutcome {
            failures,
            test_checks_executed: executed,
        });
    }

    let failed: Vec<&&Check> = checks.iter().filter(|c| !truthy(c, "passed")).collect();
    let mut reasons = Vec::new();
    for c in failed.iter().take(5) {
        let kind = match c.get("kind") {
            Some(Value::String(s)) if !s.is_empty() => s.as_str(),
            _ => "CHECK",
        };
        let err = match c.get("error") {
            Some(Value::String(s)) if !s.is_empty() => s.as_str(),
            _ => "check returned falsy",
        };
        reasons.push(format!(
            "executable_ac: {kind} {} FAILED \u{2014} {err}",
            pytext::repr_str(str_of(c, "expr"))
        ));
    }
    if failed.len() > 5 {
        reasons.push(format!(
            "executable_ac: \u{2026}and {} more failed check(s)",
            failed.len() - 5
        ));
    }
    Ok(AcOutcome {
        failures: reasons,
        test_checks_executed: executed,
    })
}

/// `_delivered_state_hint(work_order_id, project_root, db_path)`.
fn delivered_state_hint(
    conn: &Connection,
    work_order_id: &str,
    project_root: Option<&Path>,
) -> String {
    // `read_delivery_boundary`: None for no artifact, an unreadable one, or one that is not an
    // object -- and for any error, as its blanket `except` makes it.
    let boundary =
        match get_wo_artifact_envelope(conn, work_order_id, "report", "delivery_boundary") {
            Ok((Some(raw), _)) => match pyjson::loads(&raw) {
                Ok(v) if v.is_dict() => Some(v),
                _ => None,
            },
            _ => None,
        };
    let Some(boundary) = boundary else {
        return " No delivery boundary was recorded for this work order, so the gate cannot tell \
                which commit its checks were meant to run against."
            .to_string();
    };
    let start = match boundary.get("start_commit") {
        Some(PyJson::Str(s)) if !s.is_empty() => s.clone(),
        _ => return String::new(),
    };
    let mut command = Command::new("git");
    command.args(["rev-parse", "HEAD"]);
    if let Some(dir) = project_root {
        command.current_dir(dir);
    }
    let limits = ds_native::contain::Limits {
        timeout: Duration::from_secs(10),
        memory_bytes: None,
        max_output_bytes: 1 << 20,
    };
    let Ok(outcome) = ds_native::contain::run(command, &limits) else {
        return String::new();
    };
    if outcome.timed_out {
        return String::new();
    }
    let stdout = String::from_utf8_lossy(&outcome.stdout).replace("\r\n", "\n");
    let head = pytext::strip(&stdout);
    if head.is_empty() || head == start {
        return String::new();
    }
    let short = |s: &str| s.chars().take(8).collect::<String>();
    format!(
        " This work order began at {}; this checkout is at {}. The gate does not switch commits \
         for you (that could discard uncommitted work) \u{2014} run the checks where the work \
         landed.",
        short(&start),
        short(head)
    )
}

/// `run_gate_check("all_tests_pass", run_checks=True)` with a database: `(passed, reason)`.
pub fn all_tests_pass(
    conn: &Connection,
    work_order_id: &str,
    db_path: &Path,
    project_root: Option<&Path>,
    opts: &Options,
) -> Result<(bool, String)> {
    all_tests_pass_observed(
        conn,
        work_order_id,
        db_path,
        project_root,
        opts,
        &mut |_| {},
    )
}

/// [`all_tests_pass`], telling `observe` about every check that ran (see
/// [`executable_ac_observed`]): the gate runs ALL of the work order's checks, not only the
/// TEST-CHECKs it judges on.
pub fn all_tests_pass_observed(
    conn: &Connection,
    work_order_id: &str,
    db_path: &Path,
    project_root: Option<&Path>,
    opts: &Options,
    observe: &mut dyn FnMut(&Check),
) -> Result<(bool, String)> {
    let tasks = read_wo_tasks(conn, work_order_id)?;
    let results = run_executable_checks(&tasks, db_path, project_root, opts);
    all_checks(&results).iter().for_each(|c| observe(c));
    let test_checks: Vec<&Check> = all_checks(&results)
        .into_iter()
        .filter(|c| str_of(c, "kind") == "TEST-CHECK")
        .collect();
    if test_checks.is_empty() {
        return Ok((
            false,
            "all_tests_pass: UNVERIFIED \u{2014} no TEST-CHECK acceptance criteria are \
             registered across this WO's tasks (or no db context to execute them). Register a \
             TEST-CHECK AC (bare pytest node-id or 'cmd: ...') on a task, or attest a \
             design-only WO via: ds work-order attest. The test-results.md string fallback is \
             retired."
                .into(),
        ));
    }
    let failed: Vec<&&Check> = test_checks
        .iter()
        .filter(|c| !truthy(c, "passed"))
        .collect();
    if failed.is_empty() {
        return Ok((true, String::new()));
    }
    let unaddressed: Vec<&&&Check> = failed.iter().filter(|c| truthy(c, "unaddressed")).collect();
    if !unaddressed.is_empty() && unaddressed.len() == failed.len() {
        let detail: Vec<String> = unaddressed
            .iter()
            .take(3)
            .map(|c| {
                let err = match c.get("error") {
                    Some(Value::String(s)) if !s.is_empty() => s.as_str(),
                    _ => "target not found",
                };
                format!("{}: {err}", pytext::repr_str(str_of(c, "expr")))
            })
            .collect();
        return Ok((
            false,
            format!(
                "all_tests_pass: UNVERIFIED \u{2014} {} TEST-CHECK(s) could not be RUN (target \
                 not found), none actually failed. This is not a verdict about the work: verify \
                 from the branch/commit where it landed, or repoint the criterion \u{2014} {}{}",
                unaddressed.len(),
                detail.join("; "),
                delivered_state_hint(conn, work_order_id, project_root)
            ),
        ));
    }
    let detail: Vec<String> = failed
        .iter()
        .take(3)
        .map(|c| match c.get("error") {
            Some(Value::String(s)) if !s.is_empty() => s.clone(),
            _ => format!("TEST-CHECK {} failed", pytext::repr_str(str_of(c, "expr"))),
        })
        .collect();
    let note = if unaddressed.is_empty() {
        String::new()
    } else {
        format!(
            " ({} of these could not be run at all \u{2014} misaddressed rather than failing)",
            unaddressed.len()
        )
    };
    Ok((
        false,
        format!(
            "all_tests_pass: {} TEST-CHECK(s) failed{note} \u{2014} {}",
            failed.len(),
            detail.join("; ")
        ),
    ))
}
