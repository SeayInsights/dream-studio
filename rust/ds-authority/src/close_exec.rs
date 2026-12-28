//! The gates of a close, evaluated for real.
//!
//! `close_gates.rs` ports the NON-executing preview (`run_gate_check(run_checks=False,
//! read_planning_dir=False)`); this module is `run_gate_check(run_checks=True,
//! read_planning_dir=True)` and `_evaluate_gates`, which `close_work_order` runs. The
//! differences from the preview are the ones Python has:
//!
//! - an artifact is read from the authority and then from the work order's `.planning`
//!   directory (`artifacts::artifact_with_envelope`), so nothing is "not run for want of a
//!   directory";
//! - the gates that read `.planning` only (`spec_approved`, `design_critique`,
//!   `game_validate`, `anti_slop_passed`, `independent_review_passed`) read it;
//! - provenance staleness asks git, through [`CommitProbe`], which commits landed after the
//!   artifact's recorded sha;
//! - `all_tests_pass` runs the work order's TEST-CHECKs. They are a subprocess, so the caller
//!   passes a closure (the door passes `ds_checks::all_tests_pass`).
//!
//! Two quirks of the Python are kept on purpose. `independent_review_passed` first tests
//! `"VERDICT: PASS" in content.upper().replace(" ", "")...`, which can never be true (the needle
//! holds the space that was just removed), so the regular expression below decides alone.
//! `design_critique`'s "is empty" branch tests a value `unwrap` never makes `None`, so it is
//! unreachable and not ported.

use std::path::Path;
use std::sync::OnceLock;

use regex::Regex;
use rusqlite::types::Value as Sql;
use rusqlite::Connection;

use crate::artifacts::{artifact_with_envelope, read_text, unwrap};
use crate::close_gates::{
    design_brief_locked, envelope_required, evaluate_api_contract, is_security_blocked,
    wo_created_at, Ctx, KNOWN_GATES, PY_S,
};
use crate::close_review::{independent_review_gate, provenance_staleness, CommitProbe};
use crate::error::{AuthorityError, Result};

/// What the executing gates read from outside the authority.
pub struct GateEnv<'a> {
    pub conn: &'a Connection,
    /// `<root>/work-orders/<id>/` holds the on-disk copies.
    pub planning_root: &'a Path,
    pub probe: &'a dyn CommitProbe,
    /// `design_brief_staling_types()`.
    pub staling_types: &'a [String],
}

fn unsupported<T>(why: impl Into<String>) -> Result<T> {
    Err(AuthorityError::Unsupported(why.into()))
}

fn pass() -> Result<(bool, String)> {
    Ok((true, String::new()))
}

fn fail(reason: String) -> Result<(bool, String)> {
    Ok((false, reason))
}

fn wo_dir(env: &GateEnv<'_>, wo: &str) -> std::path::PathBuf {
    env.planning_root.join("work-orders").join(wo)
}

/// The text of a `.planning` file, or `None` when it is not a file.
fn disk_text(env: &GateEnv<'_>, wo: &str, name: &str) -> Result<Option<String>> {
    let path = wo_dir(env, wo).join(name);
    if !path.is_file() {
        return Ok(None);
    }
    read_text(&path).map(Some)
}

/// The zero of every Unicode decimal-digit block (Unicode 15.0, as CPython 3.12 has it): a
/// digit's value is its distance from the zero below it.
const DIGIT_ZEROS: &[u32] = &[
    0x30, 0x660, 0x6F0, 0x7C0, 0x966, 0x9E6, 0xA66, 0xAE6, 0xB66, 0xBE6, 0xC66, 0xCE6, 0xD66,
    0xDE6, 0xE50, 0xED0, 0xF20, 0x1040, 0x1090, 0x17E0, 0x1810, 0x1946, 0x19D0, 0x1A80, 0x1A90,
    0x1B50, 0x1BB0, 0x1C40, 0x1C50, 0xA620, 0xA8D0, 0xA900, 0xA9D0, 0xA9F0, 0xAA50, 0xABF0, 0xFF10,
    0x104A0, 0x10D30, 0x11066, 0x110F0, 0x11136, 0x111D0, 0x112F0, 0x11450, 0x114D0, 0x11650,
    0x116C0, 0x11730, 0x118E0, 0x11950, 0x11C50, 0x11D50, 0x11DA0, 0x11F50, 0x16A60, 0x16AC0,
    0x16B50, 0x1D7CE, 0x1D7D8, 0x1D7E2, 0x1D7EC, 0x1D7F6, 0x1E140, 0x1E2F0, 0x1E4F0, 0x1E950,
    0x1FBF0,
];

/// `int(text)` for a run of Unicode decimal digits, as far as the gate needs it: the value
/// when it is below `cap`, else `cap`.
fn int_capped(digits: &str, cap: u32) -> Result<u32> {
    let mut value: u64 = 0;
    let mut count = 0usize;
    for c in digits.chars() {
        let cp = c as u32;
        let Some(zero) = DIGIT_ZEROS
            .iter()
            .rev()
            .find(|z| **z <= cp && cp - **z < 10)
        else {
            return unsupported(format!(
                "U+{cp:04X} is a decimal digit this port has no value for"
            ));
        };
        count += 1;
        value = (value * 10 + u64::from(cp - zero)).min(u64::from(cap));
    }
    if count > 4300 {
        return unsupported("int() refuses more than 4300 digits (ValueError in Python)");
    }
    Ok(value as u32)
}

fn score_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(&format!(r"Score:{s}*(\d+)/(\d+)", s = PY_S)).expect("score pattern")
    })
}

/// `re.search(r"VERDICT\s*:\s*PASS", content, re.IGNORECASE)`: under IGNORECASE `i` also
/// matches U+0130 and U+0131 and `s` matches U+017F.
fn verdict_pass_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(&format!(
            r"[vV][eE][rR][dD][iI\x{{130}}\x{{131}}][cC][tT]{s}*:{s}*[pP][aA][sS\x{{17f}}][sS\x{{17f}}]",
            s = PY_S
        ))
        .expect("verdict pattern")
    })
}

/// `run_gate_check(gate_name, run_checks=True, read_planning_dir=True)`: `(passed, reason)`.
pub fn run_gate_check(
    env: &GateEnv<'_>,
    gate_name: &str,
    work_order_id: &str,
    project_id: &Sql,
    all_tests_pass: &mut dyn FnMut() -> Result<(bool, String)>,
) -> Result<(bool, String)> {
    let (conn, wo) = (env.conn, work_order_id);
    if gate_name.is_empty() {
        return pass();
    }
    match gate_name {
        "design_brief_locked" => design_brief_locked(&Ctx {
            conn,
            work_order_id: wo,
            project_id,
            staling_types: env.staling_types,
        }),
        "api_contract_exists" => {
            let (contract, envelope) =
                artifact_with_envelope(conn, wo, "api_contract", Some(env.planning_root))?;
            let missing = envelope_required(
                conn,
                wo,
                &envelope,
                "api-contract.md",
                "Regenerate the contract and store it via set_wo_artifact.",
            )?;
            if let (Some(m), Some(_)) = (&missing, &contract) {
                return fail(format!("api_contract_exists: {m}"));
            }
            if let Some(stale) = provenance_staleness(conn, wo, &envelope, env.probe)? {
                return fail(format!(
                    "api_contract_exists: api-contract.md is stale \u{2014} {stale}. Regenerate \
                     the contract and re-store the artifact."
                ));
            }
            contract_verdict(conn, wo, contract.as_deref(), "api_contract_exists")
        }
        "api_contract_and_security_review" => {
            let (contract, _) =
                artifact_with_envelope(conn, wo, "api_contract", Some(env.planning_root))?;
            let (ok, reason) = contract_verdict(
                conn,
                wo,
                contract.as_deref(),
                "api_contract_and_security_review",
            )?;
            if !ok {
                return Ok((ok, reason));
            }
            let (scan, _) =
                artifact_with_envelope(conn, wo, "security_scan", Some(env.planning_root))?;
            if scan.is_none() {
                return fail("api_contract_and_security_review: security-scan.md not found".into());
            }
            pass()
        }
        "spec_approved" => {
            if wo_dir(env, wo).join("spec.md").is_file() {
                pass()
            } else {
                fail("spec_approved: spec.md not found".into())
            }
        }
        "all_tests_pass" => all_tests_pass(),
        "design_critique" => design_critique(env, wo),
        "security_scan" => {
            let (content, envelope) =
                artifact_with_envelope(conn, wo, "security_scan", Some(env.planning_root))?;
            let Some(content) = content else {
                return fail("security_scan: security-scan.md not found".into());
            };
            if let Some(m) = envelope_required(
                conn,
                wo,
                &envelope,
                "security-scan.md",
                "Re-run the security audit and store the result via set_wo_artifact.",
            )? {
                return fail(format!("security_scan: {m}"));
            }
            if let Some(stale) = provenance_staleness(conn, wo, &envelope, env.probe)? {
                return fail(format!(
                    "security_scan: security-scan.md is stale \u{2014} {stale}. Re-run the \
                     security audit and re-store the artifact."
                ));
            }
            if is_security_blocked(&content) {
                return fail("security_scan: security-scan.md reports a BLOCKED finding".into());
            }
            pass()
        }
        "game_validate" => {
            if wo_dir(env, wo).join("game-validate.md").is_file() {
                pass()
            } else {
                fail("game_validate: game-validate.md not found".into())
            }
        }
        "anti_slop_passed" => {
            let Some(lint) = disk_text(env, wo, "lint-results.md")? else {
                return fail(
                    "anti_slop_passed: lint-results.md not found. Run a design lint check and \
                     record its PASSED or BLOCKED result for this work order; the optional \
                     catalog provides the ds-website lint-artifact.py helper."
                        .into(),
                );
            };
            let upper = lint.to_uppercase();
            if upper.contains("BLOCKED") {
                return fail("anti_slop_passed: lint-results.md contains BLOCKED".into());
            }
            if !upper.contains("PASSED") {
                return fail("anti_slop_passed: lint-results.md does not contain PASSED".into());
            }
            pass()
        }
        "independent_review_passed" => {
            let Some(content) = disk_text(env, wo, "independent-review.md")? else {
                return fail(
                    "independent_review_passed: independent-review.md not found. The \
                     execute-work-orders workflow writes this via the independent-review node."
                        .into(),
                );
            };
            if verdict_pass_re().is_match(&content) {
                pass()
            } else {
                fail(
                    "independent_review_passed: independent-review.md does not contain \
                     'VERDICT: PASS'"
                        .into(),
                )
            }
        }
        "independent_review" => {
            independent_review_gate(conn, wo, Some(env.planning_root), env.probe)
        }
        other => fail(format!(
            "{other}: unrecognised gate \u{2014} close_gates.run_gate_check has no check by that \
             name, so it cannot be evaluated. Known gates: {}. Correct the name on the work \
             order type, implement the gate, or close with --force (which is recorded as a \
             bypass).",
            KNOWN_GATES.join(", ")
        )),
    }
}

/// `ok, reason = evaluate_api_contract(contract, _wo_created_at(...))`, prefixed with the gate.
fn contract_verdict(
    conn: &Connection,
    wo: &str,
    contract: Option<&str>,
    gate: &str,
) -> Result<(bool, String)> {
    let (ok, reason) = match contract {
        None => (false, "api-contract.md not found".to_string()),
        Some(text) => {
            let created = wo_created_at(conn, wo)?;
            evaluate_api_contract(text, created.as_deref())?
        }
    };
    if ok {
        pass()
    } else {
        fail(format!("{gate}: {reason}"))
    }
}

fn design_critique(env: &GateEnv<'_>, wo: &str) -> Result<(bool, String)> {
    let Some(text) = disk_text(env, wo, "design-critique.md")? else {
        return fail("design_critique: design-critique.md not found".into());
    };
    let (content, envelope) = unwrap(Some(&text))?;
    let content = content.unwrap_or_default();
    if let Some(m) = envelope_required(
        env.conn,
        wo,
        &envelope,
        "design-critique.md",
        "Re-run website:critique and store the result via set_wo_artifact.",
    )? {
        return fail(format!("design_critique: {m}"));
    }
    if let Some(stale) = provenance_staleness(env.conn, wo, &envelope, env.probe)? {
        return fail(format!(
            "design_critique: design-critique.md is stale \u{2014} {stale}. Re-run \
             website:critique and re-store the artifact."
        ));
    }
    let Some(m) = score_re().captures(&content) else {
        return fail("design_critique: no 'Score: N/M' found in design-critique.md".into());
    };
    // Only the first group is read as a number; the second only has to be digits.
    let score = int_capped(&m[1], 3)?;
    if score < 3 {
        return fail(format!("design_critique: score {score} is below minimum 3"));
    }
    pass()
}

/// `_evaluate_gates`: the failure reasons of the type's pre then post gates, each split on `|`.
pub fn evaluate_gates(
    env: &GateEnv<'_>,
    pre_gate: Option<&str>,
    post_gate: Option<&str>,
    work_order_id: &str,
    project_id: &Sql,
    all_tests_pass: &mut dyn FnMut() -> Result<(bool, String)>,
) -> Result<Vec<String>> {
    let mut failures = Vec::new();
    for raw in [pre_gate, post_gate].into_iter().flatten() {
        if raw.is_empty() {
            continue;
        }
        for name in raw.split('|') {
            let (passed, reason) =
                run_gate_check(env, name, work_order_id, project_id, all_tests_pass)?;
            if !passed {
                failures.push(reason);
            }
        }
    }
    Ok(failures)
}
