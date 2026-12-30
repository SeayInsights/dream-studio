//! `ds work-order close` (`core/work_orders/close_main.py::close_work_order`, and the CLI
//! wrapper `_work_order_close` around it): evaluate every close gate, write `closed`, emit
//! `work_order.closed`, name the next work order or the finished milestone.
//!
//! The gates themselves are `ds-authority`'s (`close_exec`, `close_review`, `close_gates`,
//! `close_advisories`), `ds-checks`' (`executable_ac`, `all_tests_pass`, `main_ci`) and this
//! crate's (`symptom`, `probe`); this module is the sequence Python runs them in and the
//! document it prints. The order is the one Python's is, because the order is observable: the
//! boundary is stamped before anything is graded, the phase is checked before anything is
//! stamped, bookkeeping failures ride every exit, and the status is written by a compare-and-set
//! that only lands from a closeable phase.
//!
//! # What this door REFUSES, with nothing written, and why
//!
//! Each of these is a path of the Python door this port does not carry. A refusal names the
//! Python `ds` so no gate is ever skipped silently.
//!
//! - `--force`, `--owner-answer`: a forced close waives gates and needs an owner-answered
//!   challenge (`owner_challenge`); neither is ported.
//! - `--skip-verify`: waives the independent review; not ported.
//! - `--accept-structure`: records a structure exception before the close (a write of its own).
//! - `--message`: the operator-message close (`close_on_operator_message`).
//! - a work order bound to a checkout: resolving one revalidates the binding against git
//!   history, which this port does not do.
//! - a work order type that is not a built-in: pack manifests are not read, so whether the type
//!   is exempt from verification (and which types stale a design brief) is not known.
//! - a work order with no stored review verdict (in the authority or on the `.planning` disk)
//!   whose type is not exempt, or whose post-gate names `independent_review`: Python runs the
//!   review inline, which spawns LLM graders. Run `ds work-order verify` first.
//! - an originating symptom whose check detail would search a commit diff: Python condenses the
//!   diff with `ast`, which has no port (see [`symptom::symptom_check_detail`]).
//!
//! # Where the result differs from Python's, by design
//!
//! - a STALE stored verdict is not refreshed: re-verifying is an LLM run, so the refresh fails
//!   the way a Python refresh that raised does, and the original `verdict is stale` failure
//!   blocks the close.
//! - the report-only continuation (`_apply_report_only_continuation`) only does anything after
//!   an inline verify, which this door never runs, so it is not ported.
//! - the opt-in `main_ci` cache is not read (the close reads live in Python too).

use std::path::{Path, PathBuf};

use ds_authority::close_advisories::{
    criteria_report_for, criteria_result_fields, unverified_risk_fields,
    work_order_attachment_pressure, work_order_execution_caveat,
};
use ds_authority::close_exec::{evaluate_gates, run_gate_check, GateEnv};
use ds_authority::close_gates::{
    check_change_impact_affirmed, check_tasks_done, lookup_work_order_and_gates, structure_failure,
    BUILTIN_BRIEF_STALING_TYPES,
};
use ds_authority::close_review::{
    refresh_stale_review, stored_unreviewable_warning, waive_stored_unreviewable_verdict, Raised,
};
use ds_authority::error::AuthorityError;
use ds_authority::lifecycle::{
    transition_refusal, TERMINAL_WORK_ORDER_STATUSES, WORK_ORDER_TRANSITIONS,
};
use ds_checks::main_ci::{
    main_ci_blocks_close, main_ci_status, main_ci_warning, project_repo_root, Subprocess,
};
use rusqlite::types::Value as Sql;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Map, Value};

use crate::emit::{self, authored_trace};
use crate::probe::GitProbe;
use crate::start::BUILTIN_TYPES;
use crate::symptom::{
    check_originating_symptom, symptom_check_detail, symptom_has_executable_check,
};
use crate::{boundary, open, roots, DoorError, Env, Result};

/// The flags of `ds work-order close` this door does not carry. Any one of them being set is a
/// refusal.
#[derive(Default, Clone, Debug)]
pub struct Unported<'a> {
    pub force: bool,
    pub skip_verify: bool,
    pub owner_answer: Option<&'a str>,
    pub accept_structure: Option<&'a str>,
    pub operator_message: Option<&'a str>,
}

impl Unported<'_> {
    fn refusal(&self) -> Option<&'static str> {
        if self.operator_message.is_some() {
            Some("--message closes on the operator's say-so")
        } else if self.force {
            Some("--force waives gates and needs an owner-answered challenge")
        } else if self.owner_answer.is_some() {
            Some("--owner-answer belongs to a forced close")
        } else if self.skip_verify {
            Some("--skip-verify waives the independent review")
        } else if self.accept_structure.is_some() {
            Some("--accept-structure records a structure exception")
        } else {
            None
        }
    }
}

pub struct Options<'a> {
    pub source_root: &'a Path,
    /// `--planning-root` (default: `<cwd>/.planning`, the directory the command ran from).
    pub planning_root: Option<&'a Path>,
    pub unported: Unported<'a>,
    /// What `gh` and `git` are asked through (the real runner, or a script in a test).
    pub runner: &'a dyn Subprocess,
    pub checks: &'a ds_checks::Options,
    pub actor: Option<&'a str>,
    /// Close a work order whose criteria carry a TEST-CHECK or a SQL-CHECK. Left `false` by the
    /// binaries: rule `tests-run-by-a-different-agent` lets such a check certify a work order only
    /// when a launched run that is not one of its authors ran it, which this door never does
    /// (it declines inside a launched run) and cannot compare, so it hands those work orders to
    /// the Python close. Only the parity tests, which hold the rest of the close to what Python
    /// recorded before the rule, set it.
    pub certify_on_authored_checks: bool,
}

/// What the command prints: standard error before the document, the document, and standard
/// error after it.
pub struct Closed {
    pub doc: Value,
    pub stderr_before: Vec<String>,
    pub stderr_after: Vec<String>,
}

fn refused(why: impl std::fmt::Display) -> DoorError {
    DoorError::Refused(format!("{why}; run the Python `ds work-order close`"))
}

fn unsupported(why: &str) -> DoorError {
    DoorError::Authority(AuthorityError::Unsupported(why.to_string()))
}

fn sql_value(v: &Sql) -> Value {
    match v {
        Sql::Null => Value::Null,
        Sql::Integer(i) => json!(i),
        Sql::Real(f) => json!(f),
        Sql::Text(t) => json!(t),
        Sql::Blob(_) => Value::Null,
    }
}

/// A gate column as the optional text Python splits on `|`.
fn gate_text(v: &Sql) -> Result<Option<String>> {
    match v {
        Sql::Null => Ok(None),
        Sql::Text(t) => Ok(Some(t.clone())),
        _ => Err(unsupported("a gate column that is not text")),
    }
}

fn text_of(v: &Sql) -> Option<&str> {
    match v {
        Sql::Text(t) => Some(t),
        _ => None,
    }
}

/// `"independent_review" in [g.strip() for g in post_gate.split("|") if g.strip()]`.
fn names_independent_review(post_gate: &Option<String>) -> bool {
    post_gate.as_deref().is_some_and(|post| {
        post.split('|')
            .map(ds_authority::pytext::strip)
            .any(|g| g == "independent_review")
    })
}

fn truncated(text: &str) -> String {
    text.chars().take(200).collect()
}

/// `read_escalation(...).escalation_level >= 1`; a missing table or row is not escalated.
fn is_escalated(conn: &Connection, work_order_id: &str) -> Result<bool> {
    let level = conn
        .query_row(
            "SELECT escalation_level FROM ds_escalations WHERE work_order_id = ?",
            [work_order_id],
            |r| r.get::<_, Sql>(0),
        )
        .optional();
    match level {
        Ok(None) | Ok(Some(Sql::Null)) => Ok(false),
        Ok(Some(Sql::Integer(n))) => Ok(n >= 1),
        Ok(Some(Sql::Real(f))) => Ok(f >= 1.0),
        Ok(Some(_)) => Err(unsupported("an escalation level that is not a number")),
        // `sqlite3.OperationalError` (the table is not there) is "no escalation".
        Err(rusqlite::Error::SqliteFailure(..)) => Ok(false),
        Err(e) => Err(e.into()),
    }
}

/// `str(value)` for the scalar a SQL-CHECK can produce.
fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(n) => match n.as_f64() {
            Some(f) if n.is_f64() => ds_authority::pytext::repr_float(f),
            _ => n.to_string(),
        },
        Value::Null => "None".into(),
        other => other.to_string(),
    }
}

/// `_emit_validation_result_event`: one `validation.result_recorded` event per executed check,
/// best effort (a telemetry failure never breaks a check run or a close).
fn emit_validation_result(env: &Env, now: &str, check: &ds_checks::Check) {
    let passed = check.get("passed").is_some_and(boundary::truthy);
    let status = if passed { "passed" } else { "failed" };
    let error = check.get("error").filter(|e| boundary::truthy(e));
    let summary = match error {
        Some(e) => e.clone(),
        None => {
            let shown = match check.get("result").filter(|r| boundary::truthy(r)) {
                Some(r) => py_str(r),
                None => String::new(),
            };
            let shown: String = shown.chars().take(500).collect();
            if shown.is_empty() {
                Value::Null
            } else {
                json!(shown)
            }
        }
    };
    let event = emit::envelope(
        env,
        "validation.result_recorded",
        json!({
            "validation_type": check.get("kind").cloned().unwrap_or(Value::Null),
            "status": status,
            "outcome_status": status,
            "command": check.get("expr").cloned().unwrap_or(Value::Null),
            "summary": summary,
        }),
        "info",
        json!({"domain": "telemetry"}),
        now,
    );
    let _ = emit::spool_event(env, &event);
}

fn ir_gate(
    genv: &GateEnv<'_>,
    wo: &str,
    project_id: &Sql,
    tests: &mut dyn FnMut() -> ds_authority::Result<(bool, String)>,
) -> ds_authority::Result<(bool, String)> {
    run_gate_check(genv, "independent_review", wo, project_id, tests)
}

fn closeable_statuses() -> Vec<&'static str> {
    WORK_ORDER_TRANSITIONS
        .iter()
        .filter(|(_, moves)| moves.contains(&"closed"))
        .map(|(status, _)| *status)
        .collect()
}

fn placeholders(n: usize) -> String {
    vec!["?"; n].join(",")
}

fn bookkeeping_into(out: &mut Map<String, Value>, bookkeeping: &[(String, String)]) {
    for (k, v) in bookkeeping {
        out.insert(k.clone(), json!(v));
    }
}

/// `{**bookkeeping, "ok": False, ...}`: the bookkeeping keys first, then the rest.
fn failure_doc(bookkeeping: &[(String, String)], rest: Vec<(&str, Value)>) -> Value {
    let mut m = Map::new();
    bookkeeping_into(&mut m, bookkeeping);
    for (k, v) in rest {
        m.insert(k.to_string(), v);
    }
    Value::Object(m)
}

/// `close_work_order` plus the printing of `_work_order_close`.
pub fn close_work_order(env: &Env, work_order_id: &str, opts: &Options<'_>) -> Result<Closed> {
    let wo = work_order_id;
    if let Some(why) = opts.unported.refusal() {
        return Err(refused(why));
    }
    crate::refuse_inside_a_launched_run("work-order close")?;
    let planning_root: PathBuf = match opts.planning_root {
        Some(p) => p.to_path_buf(),
        None => match &env.cwd {
            Some(cwd) => cwd.join(".planning"),
            None => std::env::current_dir()
                .unwrap_or_default()
                .join(".planning"),
        },
    };
    let p_root = planning_root.as_path();

    // `_require_db` raises when the authority is not there.
    let conn = open(env)?;

    // `checkout_binding_error`: a root that cannot be resolved for a reason that is a failure
    // (an unknown work order among them) stops the close before anything is stamped.
    let probe = GitProbe { db: &env.db };
    probe.supported(wo).map_err(refused)?;
    let resolved = roots::resolve(&env.db, wo);
    if let Some(reason) = resolved.reason.as_deref().filter(|r| {
        [
            "bound checkout unavailable:",
            "authority unavailable:",
            "authority query failed:",
        ]
        .iter()
        .any(|prefix| r.starts_with(prefix))
    }) {
        return Ok(Closed {
            doc: json!({"ok": false, "error": reason, "work_order_id": wo}),
            stderr_before: vec![],
            stderr_after: vec![],
        });
    }

    // CLOSED COMES AFTER PUSHED. Checked before anything below writes, so a refused close
    // leaves no boundary stamp or ownership claim behind.
    let status_row: Option<Option<String>> = conn
        .query_row(
            "SELECT status FROM business_work_orders WHERE work_order_id = ?",
            [wo],
            |r| r.get::<_, Option<String>>(0),
        )
        .optional()?;
    if let Some(status) = &status_row {
        if let Some(refusal) = transition_refusal(wo, status.as_deref(), "closed") {
            return Ok(Closed {
                doc: json!({"ok": false, "error": refusal, "status": status,
                            "phase_refused": true}),
                stderr_before: vec![],
                stderr_after: vec![],
            });
        }
    }

    // Rule `tests-run-by-a-different-agent`: a passing TEST-CHECK or SQL-CHECK (the query is the
    // author's text too) certifies a work order only when a launched run that is not one of its
    // authors ran it, which only the Python close compares. This door never runs inside a launched
    // run, so every such check it ran would be the unknown runner's. A work order that registers
    // one is therefore Python's, decided before the first write and after the phase refusal,
    // which Python prints first and so Python's answer to a phase refusal stays this door's.
    // (`LIKE` over-matches a mention that is not a check line; that declines, never closes.)
    let registers_an_authored_check: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM business_tasks WHERE work_order_id = ? \
         AND (acceptance_criteria LIKE '%TEST-CHECK%' OR acceptance_criteria LIKE '%SQL-CHECK%'))",
        [wo],
        |r| r.get(0),
    )?;
    if registers_an_authored_check && !opts.certify_on_authored_checks {
        return Err(refused(
            "a TEST-CHECK or SQL-CHECK must be run by someone other than the work order's \
             authors, which only the Python close compares",
        ));
    }

    // What this port cannot do is decided here, before the first write. Python reaches the
    // same facts later and, for a missing verdict, runs the LLM graders.
    if let Some(early) = lookup_work_order_and_gates(&conn, wo)? {
        let type_id = &early.row[3];
        if let Some(t) = text_of(type_id).filter(|t| !t.is_empty()) {
            if !BUILTIN_TYPES.contains(&t) {
                return Err(refused(format!(
                    "work order type {t:?} is not one of the built-in types; pack manifests are \
                     not read by this port, so whether it is exempt from independent review is \
                     not known"
                )));
            }
        } else if !matches!(type_id, Sql::Null) && !matches!(type_id, Sql::Text(_)) {
            return Err(unsupported("a work order type that is not text"));
        }
        let post = gate_text(&early.post_gate)?;
        let exempt = text_of(type_id) == Some("documentation");
        if names_independent_review(&post) || !exempt {
            let stored = ds_authority::artifacts::get_wo_artifact(&conn, wo, "review_verdict", "")?
                .is_some();
            let on_disk = p_root
                .join("work-orders")
                .join(wo)
                .join("review-verdict.json")
                .is_file();
            if !stored && !on_disk {
                return Err(DoorError::Refused(format!(
                    "work order {wo} has no review verdict, and running the independent review \
                     inline spawns LLM graders, which this port does not do; run `ds work-order \
                     verify {wo}` first (nothing has been written)"
                )));
            }
        }
    }
    drop(conn);

    // WO-BOUNDARY-OPEN-END: pin the boundary's end BEFORE anything grades this work order,
    // then claim the commits. Two operations, two reports.
    let root = roots::resolve_project_root(&env.db, wo);
    let now = env.now();
    let mut bookkeeping: Vec<(String, String)> = Vec::new();
    let end = boundary::record_end(env, wo, root.as_deref(), &now);
    let failed = end.get("recorded") == Some(&Value::Bool(false))
        || end.get("end_recorded") == Some(&Value::Bool(false));
    if failed {
        let text = |k: &str| {
            end.get(k)
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(String::from)
        };
        let why = text("reason")
            .or_else(|| text("end_record_error"))
            .unwrap_or_else(|| "end stamp failed".into());
        bookkeeping.push(("delivery_boundary_error".into(), truncated(&why)));
    }
    if let Err(text) = boundary::record_ownership(env, wo, root.as_deref(), &now) {
        bookkeeping.push(("commit_ownership_error".into(), text));
    }

    // T2: flush pending `task.completed` events into the read model before reading the tasks.
    emit::sync_tick(env);

    let conn = open(env)?;
    let Some(meta) = lookup_work_order_and_gates(&conn, wo)? else {
        return Ok(Closed {
            doc: failure_doc(
                &bookkeeping,
                vec![
                    ("ok", json!(false)),
                    ("error", json!(format!("Work order not found: {wo}"))),
                ],
            ),
            stderr_before: vec![],
            stderr_after: vec![],
        });
    };
    let title = meta.row[1].clone();
    let project_id = meta.row[4].clone();
    let milestone_id = text_of(&meta.row[5])
        .filter(|m| !m.is_empty())
        .map(String::from);
    let originating_symptom = meta.row[6].clone();
    let type_id = text_of(&meta.row[3]).map(String::from);
    let pre_gate = gate_text(&meta.pre_gate)?;
    let post_gate = gate_text(&meta.post_gate)?;
    let ir_in_post = names_independent_review(&post_gate);
    let verify_default_on = type_id.as_deref() != Some("documentation");

    let staling_types: Vec<String> = BUILTIN_BRIEF_STALING_TYPES
        .iter()
        .map(|s| s.to_string())
        .collect();
    let genv = GateEnv {
        conn: &conn,
        planning_root: p_root,
        probe: &probe,
        staling_types: &staling_types,
    };
    let project_root = roots::resolve_project_root(&env.db, wo);
    let mut tests_pass = || {
        ds_checks::all_tests_pass_observed(
            &conn,
            wo,
            &env.db,
            project_root.as_deref(),
            opts.checks,
            &mut |check| emit_validation_result(env, &now, check),
        )
    };

    let mut gate_failures = evaluate_gates(
        &genv,
        pre_gate.as_deref(),
        post_gate.as_deref(),
        wo,
        &project_id,
        &mut tests_pass,
    )?;

    // WO-GRADER-ADVERSARIAL: independent review is default-on for every type but the exempt.
    if verify_default_on && !ir_in_post {
        let (first_ok, first_reason) = ir_gate(&genv, wo, &project_id, &mut tests_pass)?;
        let mut meta_notes = Map::new();
        let mut rerun = || -> std::result::Result<(bool, Option<String>), Raised> {
            ir_gate(&genv, wo, &project_id, &mut tests_pass)
                .map(|(ok, reason)| (ok, Some(reason)))
                .map_err(|e| Raised {
                    class: "Unsupported".into(),
                    message: e.to_string(),
                })
        };
        let mut verify = || -> std::result::Result<(), Raised> {
            Err(Raised {
                class: "RuntimeError".into(),
                message: "re-verifying spawns LLM graders, which this port does not do".into(),
            })
        };
        let (ir_ok, ir_reason) = refresh_stale_review(
            first_ok,
            Some(first_reason),
            false,
            &mut rerun,
            &mut verify,
            &mut meta_notes,
        );
        if !ir_ok {
            gate_failures.push(ir_reason.unwrap_or_default());
        }
    }

    // How much of this close rests on computation. A report, never a block.
    let criteria_report = criteria_report_for(&conn, wo);

    // The always-on acceptance-criteria gate: run every executable check across every task.
    let ac = ds_checks::executable_ac_observed(
        &conn,
        wo,
        &env.db,
        project_root.as_deref(),
        opts.checks,
        &mut |check| emit_validation_result(env, &now, check),
    )?;
    let ac_failures = ac.failures.clone();
    gate_failures.extend(ac_failures.iter().cloned());

    // The originating symptom, re-run in the work order's own repository.
    let mut symptom_checks: Vec<Value> = Vec::new();
    if let Some(symptom) = text_of(&originating_symptom).filter(|s| !s.is_empty()) {
        let symptom_root: PathBuf = project_root
            .clone()
            .unwrap_or_else(|| opts.source_root.to_path_buf());
        if let Some(failure) =
            check_originating_symptom(symptom, &env.db, Some(&symptom_root), opts.checks)
        {
            gate_failures.push(failure);
        } else if !symptom_has_executable_check(symptom) {
            bookkeeping.push((
                "symptom_not_executable".into(),
                "the originating symptom carries no SQL-CHECK or TEST-CHECK, so this close \
                 rested on no executable root-cause evidence"
                    .into(),
            ));
        }
        symptom_checks = symptom_check_detail(
            symptom,
            &env.db,
            Some(wo),
            Some(&symptom_root),
            text_of(&title),
        )
        .map_err(refused)?;
    } else if !matches!(originating_symptom, Sql::Null | Sql::Text(_)) {
        return Err(unsupported("an originating symptom that is not text"));
    }

    // Nothing left hanging.
    gate_failures.extend(check_tasks_done(&conn, wo)?);

    // The two structural invariants, unless a recorded exception accepts them.
    if let Some(failure) = structure_failure(&conn, wo)? {
        gate_failures.push(failure);
    }

    // Change-impact affirmation.
    gate_failures.extend(check_change_impact_affirmed(&conn, wo)?);

    // An escalated work order must re-close through a passing review, force or no.
    let escalated = is_escalated(&conn, wo)?;

    // A verdict stored by an earlier call that was UNREVIEWABLE is waived when every
    // acceptance criterion passes and the work order is not escalated.
    let (remaining, waived) =
        waive_stored_unreviewable_verdict(&gate_failures, &ac_failures, escalated);
    gate_failures = remaining;
    if let Some(warning) = stored_unreviewable_warning(&waived) {
        bookkeeping.push(("verify_warning".into(), warning));
    }

    if escalated {
        let ir_failures: Vec<&String> = gate_failures
            .iter()
            .filter(|f| f.starts_with("independent_review"))
            .collect();
        if !ir_failures.is_empty() {
            return Ok(Closed {
                doc: failure_doc(
                    &bookkeeping,
                    vec![
                        ("ok", json!(false)),
                        (
                            "error",
                            json!(
                                "Escalated work order requires a passing independent review \
                                 before re-close \u{2014} this gate cannot be bypassed with force."
                            ),
                        ),
                        ("failures", json!(ir_failures)),
                        ("escalated", json!(true)),
                    ],
                ),
                stderr_before: vec![],
                stderr_after: vec![],
            });
        }
    }

    if !gate_failures.is_empty() {
        return Ok(Closed {
            doc: failure_doc(
                &bookkeeping,
                vec![
                    ("ok", json!(false)),
                    ("error", json!("Gate check failed")),
                    ("failures", json!(gate_failures)),
                ],
            ),
            stderr_before: vec![],
            stderr_after: vec![],
        });
    }

    // MAIN MUST BE GREEN. Read live, in the work order's own repository. Only a KNOWN red main
    // refuses; unknown (no `gh`, a rate limit) does not.
    let project_text = text_of(&project_id);
    let ci_root = project_repo_root(Some(&env.db), project_text);
    if let Some(root) = &ci_root {
        if let Some(state) = main_ci_blocks_close(opts.runner, root, false, &now) {
            return Ok(Closed {
                doc: failure_doc(
                    &bookkeeping,
                    vec![
                        ("ok", json!(false)),
                        (
                            "error",
                            json!(
                                "main is RED, so this work order is not done: the work is on \
                                 the default branch and the default branch is failing. Fix \
                                 main, or close with --force if this red is not yours (the \
                                 bypass is recorded)."
                            ),
                        ),
                        ("main_ci", Value::Object(state)),
                        ("failures", json!(["main_ci_green"])),
                    ],
                ),
                stderr_before: vec![],
                stderr_after: vec![],
            });
        }
    }

    // THE PHASE IS HELD, NOT JUST CHECKED: the write carries the condition itself.
    let closeable = closeable_statuses();
    let landed = {
        let sql = format!(
            "UPDATE business_work_orders SET status = ?, closed_at = ?, updated_at = ?, \
             last_updated_at = ? WHERE work_order_id = ? AND status IN ({})",
            placeholders(closeable.len())
        );
        let mut params: Vec<&dyn rusqlite::ToSql> = vec![&"closed", &now, &now, &now, &wo];
        params.extend(closeable.iter().map(|s| s as &dyn rusqlite::ToSql));
        conn.execute(&sql, params.as_slice())?
    };
    if landed == 0 {
        let now_status: Option<String> = conn
            .query_row(
                "SELECT status FROM business_work_orders WHERE work_order_id = ?",
                [wo],
                |r| r.get::<_, Option<String>>(0),
            )
            .optional()?
            .flatten();
        let error = transition_refusal(wo, now_status.as_deref(), "closed").unwrap_or_else(|| {
            format!(
                "Work order {wo} changed phase while closing ({}).",
                now_status.as_deref().unwrap_or("None")
            )
        });
        return Ok(Closed {
            doc: failure_doc(
                &bookkeeping,
                vec![
                    ("ok", json!(false)),
                    ("error", json!(error)),
                    ("status", json!(now_status)),
                    ("phase_refused", json!(true)),
                ],
            ),
            stderr_before: vec![],
            stderr_after: vec![],
        });
    }

    let trace = authored_trace(
        &[
            ("work_order_id", json!(wo)),
            (
                "milestone_id",
                milestone_id.as_ref().map_or(Value::Null, |m| json!(m)),
            ),
            ("project_id", sql_value(&project_id)),
        ],
        opts.actor,
    );
    let closed_event = emit::envelope(
        env,
        "work_order.closed",
        json!({"work_order_id": wo, "title": sql_value(&title),
               "project_id": sql_value(&project_id), "forced": false}),
        "info",
        trace,
        &now,
    );
    let _ = emit::spool_event(env, &closed_event);

    // The next work order in the milestone, or the milestone is done.
    let mut next_wo: Option<Value> = None;
    let mut milestone_complete = false;
    if let Some(milestone) = &milestone_id {
        let next = conn
            .query_row(
                "SELECT work_order_id, title, work_order_type, sequence_order \
                 FROM business_work_orders \
                 WHERE milestone_id = ? AND work_order_id != ? AND status = 'created' \
                 ORDER BY sequence_order ASC NULLS LAST, created_at ASC LIMIT 1",
                rusqlite::params![milestone, wo],
                |r| {
                    Ok((
                        r.get::<_, Sql>(0)?,
                        r.get::<_, Sql>(1)?,
                        r.get::<_, Sql>(2)?,
                        r.get::<_, Sql>(3)?,
                    ))
                },
            )
            .optional()?;
        if let Some((id, next_title, kind, sequence)) = next {
            let id_text = text_of(&id).unwrap_or_default().to_string();
            next_wo = Some(json!({
                "work_order_id": sql_value(&id),
                "title": sql_value(&next_title),
                "type": sql_value(&kind),
                "sequence_order": sql_value(&sequence),
                "next_command": format!("ds work-order start {id_text}"),
            }));
        } else {
            let sql = format!(
                "SELECT COUNT(*) FROM business_work_orders WHERE milestone_id = ? \
                 AND work_order_id != ? AND status NOT IN ({})",
                placeholders(TERMINAL_WORK_ORDER_STATUSES.len())
            );
            let mut params: Vec<&dyn rusqlite::ToSql> = vec![milestone, &wo];
            params.extend(
                TERMINAL_WORK_ORDER_STATUSES
                    .iter()
                    .map(|s| s as &dyn rusqlite::ToSql),
            );
            let open_count: i64 = conn.query_row(&sql, params.as_slice(), |r| r.get(0))?;
            milestone_complete = open_count == 0;
        }
    }

    let mut result = Map::new();
    result.insert("ok".into(), json!(true));
    result.insert("work_order_id".into(), json!(wo));
    result.insert("title".into(), sql_value(&title));
    result.insert("status".into(), json!("closed"));
    result.insert("forced".into(), json!(false));
    result.insert("bypassed_gates".into(), json!([]));
    if !symptom_checks.is_empty() {
        result.insert("symptom_checks".into(), Value::Array(symptom_checks));
    }
    bookkeeping_into(&mut result, &bookkeeping);
    for (k, v) in criteria_result_fields(&criteria_report) {
        result.insert(k, v);
    }

    // Advisories: they state the basis of the close, they never block it.
    if let Some(caveat) =
        work_order_execution_caveat(&conn, wo, Some(p_root), ac.test_checks_executed > 0)
    {
        result.insert("test_execution_warning".into(), json!(caveat));
    }
    if let Some(pressure) = work_order_attachment_pressure(&conn, wo, Some(p_root)) {
        result.insert("attachment_pressure".into(), json!(pressure));
    }
    // WO-MAINRED-VISIBILITY: the Dream Studio checkout's own main, read live.
    if let Ok(state) = main_ci_status(opts.runner, Some(opts.source_root), 5, &now) {
        let state = Value::Object(state);
        if let Ok(Some(warning)) = main_ci_warning(Some(&state)) {
            if !warning.is_empty() {
                result.insert("main_ci_warning".into(), json!(warning));
                result.insert("main_ci".into(), state);
            }
        }
    }
    for (k, v) in unverified_risk_fields(&conn, wo, Some(p_root)) {
        result.insert(k, v);
    }
    if let Some(next) = &next_wo {
        let next_id = next["work_order_id"]
            .as_str()
            .unwrap_or_default()
            .to_string();
        let next_title = match &next["title"] {
            Value::String(s) => s.clone(),
            Value::Null => "None".to_string(),
            other => other.to_string(),
        };
        result.insert("next_work_order".into(), next.clone());
        result.insert("next_command".into(), next["next_command"].clone());
        let seq = match &next["sequence_order"] {
            Value::Null => String::new(),
            Value::Number(n) => format!(" (seq={n})"),
            other => format!(" (seq={other})"),
        };
        result.insert(
            "next_block".into(),
            json!(format!(
                "NEXT WORK ORDER: {next_title}{seq} / ID: {next_id} / Run: ds work-order start \
                 {next_id}"
            )),
        );
    } else if milestone_complete && milestone_id.is_some() {
        let m = milestone_id.clone().unwrap_or_default();
        result.insert("milestone_complete".into(), json!(true));
        result.insert("milestone_id".into(), json!(m));
        result.insert(
            "next_command".into(),
            json!(format!("ds milestone close {m}")),
        );
        result.insert(
            "next_block".into(),
            json!(format!("MILESTONE COMPLETE / Run: ds milestone close {m}")),
        );
    } else {
        result.insert("next_block".into(), json!("NO NEXT WORK ORDER FOUND"));
    }
    drop(conn);

    // Flush `work_order.closed` through the projections so the read model shows `closed`.
    emit::sync_tick(env);

    // `_work_order_close`: the advisories are also printed, to standard error.
    let mut stderr_before = Vec::new();
    if let Some(Value::String(w)) = result
        .get("main_ci_warning")
        .filter(|w| w.as_str() != Some(""))
    {
        stderr_before.push(format!("[main-ci] {w}"));
    }
    if let Some(Value::Array(prose)) = result.get("prose_only_criteria") {
        if !prose.is_empty() {
            let names: Vec<String> = prose
                .iter()
                .map(|c| match c {
                    Value::String(s) => s.clone(),
                    other => other.to_string(),
                })
                .collect();
            stderr_before.push(format!(
                "[criteria] {} acceptance criterion(a) were prose, not executed: {}",
                prose.len(),
                names.join(", ")
            ));
        }
    }
    let mut stderr_after = Vec::new();
    if let Some(Value::String(block)) = result.get("next_block").filter(|b| b.as_str() != Some(""))
    {
        stderr_after.push(String::new());
        stderr_after.push(block.clone());
    }
    Ok(Closed {
        doc: Value::Object(result),
        stderr_before,
        stderr_after,
    })
}
