//! The independent-review gate of a CLOSE, as opposed to its preview.
//!
//! `close_gates.rs` ports `check_close_gates(run_checks=False, read_planning_dir=False)`, which
//! reads the authority and reports what it could not evaluate as `not_run`. A close evaluates
//! the same gate for real: the verdict is read from the authority and then the work order's
//! `.planning` copy, and provenance staleness is decided by asking git whether work-order
//! commits landed after the commit the verdict was graded at. This module is that gate, plus
//! the three decisions `core/work_orders/close_main.py` takes around it:
//!
//! - [`provenance_staleness`] and [`independent_review_gate`]: `_provenance_staleness` and the
//!   `independent_review` branch of `run_gate_check` with `run_checks=True`. Git is behind
//!   [`CommitProbe`] (`artifact_envelope.wo_commits_after`), so this crate starts no process.
//! - [`refresh_stale_review`]: re-verify when, and only when, the stored verdict is stale.
//!   Verifying spawns LLM graders, which no Rust code does; the caller passes the closure and
//!   the Rust close passes one that fails. Python records a failed refresh on `meta` and hands
//!   back the original gate failure, which is exactly what the close then prints, so a Rust
//!   close that cannot re-verify refuses with the failure Python would print after a
//!   re-verify that raised.
//! - [`waive_stored_unreviewable_verdict`] and [`stored_unreviewable_warning`]: an
//!   UNREVIEWABLE verdict read back from storage is waived when every acceptance criterion
//!   passes and the work order is not escalated.
//!
//! Not ported: `waive_unreviewable_review`, which is what `--skip-verify` does. The Rust close
//! refuses `--skip-verify`, so nothing would call it.

use rusqlite::types::Value as Sql;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{json, Map, Value};

use std::path::Path;

use crate::artifacts::artifact_with_envelope;
use crate::close_gates::{envelope_has_generator, head, judge_verdict};
use crate::error::{AuthorityError, Result};
use crate::pyjson::PyJson;
use crate::pytext;

/// How the `independent_review` gate opens its refusal when the STORED verdict is an
/// unreviewable one. `close_work_order` keys its stored-verdict waiver on this.
pub const UNREVIEWABLE_VERDICT_PREFIX: &str = "independent_review: unreviewable \u{2014}";

/// `artifact_envelope.wo_commits_after`: the commits after `sha` that name the work order, in
/// first-seen order without duplicates, or `None` when the question cannot be answered (no
/// repository for the work order, no git, an unknown sha). The implementation resolves the
/// project root itself, as Python's caller does.
pub trait CommitProbe {
    fn wo_commits_after(
        &self,
        sha: &str,
        work_order_id: &str,
        title: Option<&str>,
    ) -> Option<Vec<String>>;
}

/// The work order's title as `_provenance_staleness` reads it: `None` when the row or the
/// column cannot be read (Python swallows every failure there).
fn title_for_probe(conn: &Connection, work_order_id: &str) -> Result<Option<String>> {
    let row = conn
        .query_row(
            "SELECT title FROM business_work_orders WHERE work_order_id = ?",
            [work_order_id],
            |r| r.get::<_, Sql>(0),
        )
        .optional();
    match row {
        Err(_) | Ok(None) | Ok(Some(Sql::Null)) => Ok(None),
        Ok(Some(Sql::Text(t))) => Ok(Some(t)),
        Ok(Some(_)) => Err(AuthorityError::Unsupported(
            "title is not text (Python's title.split raises AttributeError)".into(),
        )),
    }
}

/// `_provenance_staleness(run_checks=True)`: a description of the work-order commits that
/// landed after the artifact was produced, or `None` when it is fresh or staleness cannot be
/// determined (no envelope, no recorded sha, git could not answer).
pub fn provenance_staleness(
    conn: &Connection,
    work_order_id: &str,
    envelope: &Option<PyJson>,
    probe: &dyn CommitProbe,
) -> Result<Option<String>> {
    let Some(env) = envelope else {
        return Ok(None);
    };
    if !env.truthy() {
        return Ok(None);
    }
    let Some(sha) = env.get("head_commit_sha") else {
        return Ok(None);
    };
    if !sha.truthy() {
        return Ok(None);
    }
    let Some(sha) = sha.as_str() else {
        return Err(AuthorityError::Unsupported(
            "head_commit_sha is not a string (Python slices it as one)".into(),
        ));
    };
    let title = title_for_probe(conn, work_order_id)?;
    match probe.wo_commits_after(sha, work_order_id, title.as_deref()) {
        Some(newer) if !newer.is_empty() => Ok(Some(format!(
            "{} work-order commit(s) landed after it was produced (at {}; newest {})",
            newer.len(),
            head(sha, 12),
            head(&newer[0], 12)
        ))),
        _ => Ok(None),
    }
}

/// `run_gate_check("independent_review", run_checks=True)` for a caller that can read the
/// project's `.planning` directory (`planning_root`) and ask git (`probe`): `(passed, reason)`.
pub fn independent_review_gate(
    conn: &Connection,
    work_order_id: &str,
    planning_root: Option<&Path>,
    probe: &dyn CommitProbe,
) -> Result<(bool, String)> {
    let wo = work_order_id;
    let (raw, envelope) = artifact_with_envelope(conn, wo, "review_verdict", planning_root)?;
    let Some(raw) = raw else {
        return Ok((
            false,
            format!(
                "independent_review: review-verdict.json not found. Run: ds work-order verify {wo}"
            ),
        ));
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
    if let Some(stale) = provenance_staleness(conn, wo, &envelope, probe)? {
        return Ok((
            false,
            format!(
                "independent_review: verdict is stale \u{2014} {stale}. Re-run: ds work-order \
                 verify {wo}"
            ),
        ));
    }
    judge_verdict(&raw, wo)
}

/// An exception raised by a closure the caller supplied, as Python would name it.
#[derive(Debug, Clone, PartialEq)]
pub struct Raised {
    pub class: String,
    pub message: String,
}

/// `refresh_stale_review`: re-verify when, and only when, the verdict is STALE, then re-check
/// the gate.
///
/// A stale verdict is recoverable, so Python recovers it rather than stopping; if the fresh
/// verdict still fails, THAT failure is returned. It never turns a failing review into a
/// passing one: a missing or unenveloped verdict is not stale, so it is not re-verified, and
/// a forced close does not spend minutes re-verifying something it is bypassing. A refresh
/// that raises is recorded on `meta` (`independent_review_refresh_error`, text capped at 200
/// characters) and the original gate failure is returned.
pub fn refresh_stale_review(
    ir_ok: bool,
    ir_reason: Option<String>,
    force: bool,
    run_gate: &mut dyn FnMut() -> std::result::Result<(bool, Option<String>), Raised>,
    verify: &mut dyn FnMut() -> std::result::Result<(), Raised>,
    meta: &mut Map<String, Value>,
) -> (bool, Option<String>) {
    let stale = ir_reason
        .as_deref()
        .is_some_and(|r| r.contains("verdict is stale"));
    if ir_ok || !stale || force {
        return (ir_ok, ir_reason);
    }
    let attempt = (|| {
        verify()?;
        run_gate()
    })();
    match attempt {
        Ok((ok, reason)) => {
            meta.insert("independent_review_refreshed".into(), json!(true));
            (ok, reason)
        }
        Err(e) => {
            let text: String = format!("{}: {}", e.class, e.message)
                .chars()
                .take(200)
                .collect();
            meta.insert("independent_review_refresh_error".into(), json!(text));
            (ir_ok, ir_reason)
        }
    }
}

/// `waive_stored_unreviewable_verdict`: waive an UNREVIEWABLE verdict read back from storage,
/// `(remaining, waived)`.
///
/// The inline-verify waiver applies only in the call that ran verify; a verdict stored by an
/// earlier call is fresh, so verify is not re-run and that waiver never fires. This applies the
/// same rule to the stored one: the provider reporting that it could not produce a judgment
/// withholds certification without asserting the work is wrong, so it is waived when every
/// acceptance criterion passes. A stale verdict, a verdict that failed on substance, an
/// incomplete record and every other gate are untouched, as is an escalated work order, whose
/// re-close demands a genuine passing review.
pub fn waive_stored_unreviewable_verdict(
    failures: &[String],
    ac_failures: &[String],
    escalated: bool,
) -> (Vec<String>, Vec<String>) {
    if !ac_failures.is_empty() || escalated {
        return (failures.to_vec(), Vec::new());
    }
    let waived: Vec<String> = failures
        .iter()
        .filter(|f| f.starts_with(UNREVIEWABLE_VERDICT_PREFIX))
        .cloned()
        .collect();
    if waived.is_empty() {
        return (failures.to_vec(), Vec::new());
    }
    let remaining = failures
        .iter()
        .filter(|f| !waived.contains(f))
        .cloned()
        .collect();
    (remaining, waived)
}

/// The `verify_warning` a close carries when it waived a stored unreviewable verdict.
pub fn stored_unreviewable_warning(waived: &[String]) -> Option<String> {
    let first = waived.first()?;
    let rest: String = first
        .chars()
        .skip(UNREVIEWABLE_VERDICT_PREFIX.chars().count())
        .collect();
    let detail: String = pytext::strip(&rest).chars().take(300).collect();
    Some(format!(
        "independent review unreviewable (stored verdict): no judgment was produced, so this \
         close is NOT certified by a review -- {detail}"
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_unreviewable_prefix_is_what_the_gate_emits() {
        // The waiver keys on this text; the gate's own wording must start with it.
        let (ok, reason) =
            judge_verdict(r#"{"passed": false, "unreviewable": true}"#, "w").unwrap();
        assert!(!ok);
        assert!(reason.starts_with(UNREVIEWABLE_VERDICT_PREFIX), "{reason}");
    }

    #[test]
    fn a_waived_failure_list_keeps_the_other_gates() {
        let unreviewable = format!("{UNREVIEWABLE_VERDICT_PREFIX} no commits");
        let failures = vec!["tasks_done: 1 task(s)".to_string(), unreviewable.clone()];
        let (rest, waived) = waive_stored_unreviewable_verdict(&failures, &[], false);
        assert_eq!(rest, vec!["tasks_done: 1 task(s)".to_string()]);
        assert_eq!(waived, vec![unreviewable]);
    }
}
