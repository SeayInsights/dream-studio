"""Work-order close: gate preview and the close-work-order composer.

WO-GF-WO-LIFECYCLE: split from ``core/work_orders/close.py``. Holds
``check_close_gates`` (pure gate-evaluation preview) and ``close_work_order``
(the composer that re-runs gate evaluation inside the mutating connection,
mutates status, emits spool events, and computes the next-step hint). The
two structural extractions (``_check_tasks_done`` in ``close_gates.py``,
``_apply_report_only_continuation`` in ``close_continuation.py``) are called
here where their inline bodies used to sit. No other logic changes —
extracted verbatim from the original module.
"""

from __future__ import annotations

from core.work_orders.type_registry import is_verification_exempt

import json
from datetime import UTC, datetime
from pathlib import Path
from collections.abc import Callable
from typing import Any

from core.event_store.studio_db import _connect

from .close_continuation import _apply_report_only_continuation
from .close_gates import (
    GATE_FAIL,
    GATE_NOT_RUN,
    GATE_PASS,
    UNREVIEWABLE_VERDICT_PREFIX,
    _check_originating_symptom,
    symptom_has_executable_check,
    _check_tasks_done,
    _evaluate_gates,
    _preview_ac_gate,
    _preview_gates,
    _run_ac_gate,
    gate_outcome,
)
from .close_shared import _lookup_work_order_and_gates, _require_db
from .models import TERMINAL_WO_STATUSES, terminal_wo_status_placeholders
from .run_identity import author_trace, current_run
from core.work_orders.task_status import (
    CLOSEABLE_WORK_ORDER_STATUSES,
    TASK_ABANDONED_STATUSES,
    TASK_DONE_STATUSES,
    sql_placeholders,
    status_for,
    transition_refusal,
)
from core.config.sqlite_readonly import connect_read_only

# WO-GRADER-ADVERSARIAL: independent review is default-on at close for every WO
# type except those the type registry marks exempt_from_verification (no code to
# review — their deliverable is the document, and the executable_ac / attestation
# path covers them).


def check_close_gates(
    *,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
    planning_root: Path | None = None,
    run_checks: bool = True,
    read_planning_dir: bool = True,
) -> dict[str, Any]:
    """Preview gate evaluation for a work-order close. Does not change the work order.

    "Does not mutate" means the work order's status is untouched. With the default
    ``run_checks=True`` the preview still EXECUTES: each TEST-CHECK runs as a subprocess in the
    project's repository, provenance staleness runs ``git log``, and every executed check emits a
    ``validation.result_recorded`` event to the spool.

    ``run_checks=False`` is the non-executing preview (see ``_preview_without_running_checks``):
    it starts no subprocess, sends no request and writes no event, and reports every gate part
    it could not evaluate as ``not_run`` rather than passed or failed.

    ``read_planning_dir=False`` (non-executing preview only) says the caller has no project
    directory: the gates that read ``.planning`` on disk are reported ``not_run`` instead of
    failing as "not found". A server is such a caller; the ``ds`` CLI is not.

    Default-mode result, shaped like:

        {
            "ok": True | False,
            "error": str (when ok=False, e.g. WO not found),
            # When ok=True:
            "work_order_id": str,
            "title": str,
            "wo_status": str,
            "type_id": str | None,
            "project_id": str,
            "milestone_id": str | None,
            "pre_gate": str | None,
            "post_gate": str | None,
            "gates_pass": bool,
            "gate_failures": list[str],
        }
    """

    p_root = planning_root or Path.cwd() / ".planning"
    db_path = _require_db(source_root, dream_studio_home)
    if not read_planning_dir and run_checks:
        raise ValueError("read_planning_dir=False is only meaningful with run_checks=False")
    if not run_checks:
        from core.config.database import read_only_authority

        with read_only_authority():
            return _preview_without_running_checks(
                work_order_id=work_order_id,
                db_path=db_path,
                planning_root=p_root,
                read_planning_dir=read_planning_dir,
            )
    from .project_roots import checkout_binding_error

    binding_error = checkout_binding_error(work_order_id, db_path)
    if binding_error:
        return {"ok": False, "error": binding_error, "work_order_id": work_order_id}
    with _connect(db_path) as conn:
        meta = _lookup_work_order_and_gates(conn, work_order_id)
        if not meta.get("ok"):
            return meta

        failures = _evaluate_gates(
            conn,
            pre_gate=meta["pre_gate"],
            post_gate=meta["post_gate"],
            work_order_id=work_order_id,
            project_id=meta["project_id"],
            planning_root=p_root,
            db_path=db_path,
        )

        # Always-on AC gate preview.
        failures.extend(_run_ac_gate(conn, work_order_id=work_order_id, db_path=db_path))

        # R5 T1: change-impact affirmation preview (universal; pre-cutover WOs grandfathered).
        from core.gates.change_impact import check_change_impact_affirmed

        failures.extend(check_change_impact_affirmed(conn, work_order_id, db_path))

        # WO-WO-LIFECYCLE-SURFACE: the structural invariants, previewed HERE as well as
        # enforced in close_work_order. A preview that omits a blocking gate is worse than
        # no preview: it tells an author they are ready to close and then the close
        # refuses. See the rationale at the enforcement site below.
        from core.work_orders.structural_invariants import (
            check_structure,
            recorded_exception,
        )
        from core.work_orders.structural_invariants import render as _render_structure

        _structure_preview = check_structure(work_order_id, db_path=db_path)
        if _structure_preview and not recorded_exception(work_order_id, db_path=db_path):
            failures.append(_render_structure(_structure_preview, work_order_id))

    # The phase, previewed for the same reason: close refuses a work order that has not
    # reached `pushed` or `ci_issues`, and no --force changes that.
    _phase = transition_refusal(work_order_id, meta.get("wo_status"), "closed")
    if _phase:
        failures.append(_phase)

    meta["gate_failures"] = failures
    meta["gates_pass"] = not failures
    return meta


def _preview_without_running_checks(
    *, work_order_id: str, db_path: Path, planning_root: Path, read_planning_dir: bool = True
) -> dict[str, Any]:
    """``check_close_gates(run_checks=False)``: every gate that can be read, none executed.

    The same gates ``check_close_gates`` previews, in the same order -- the type's pre/post
    gates, the always-on ``executable_ac``, ``change_impact_affirmed``, the structural
    invariants, and the phase -- but each is a ``gate_outcome`` with a status of ``pass``,
    ``fail`` or ``not_run``, and:

    - no subprocess is started (TEST-CHECKs, ``git log`` for provenance staleness),
    - no event is written (``validation.result_recorded``),
    - every authority connection is ``mode=ro``: the one it holds, and, through
      ``read_only_authority()``, the readers it calls (they open ``mode=rw`` by default),
    - no authored query is evaluated: a SQL-CHECK is ``not_run`` like the other kinds.

    ``gates_pass`` is True only when every gate passed AND none went unevaluated; a result
    with anything ``not_run`` reads ``gates_pass: False`` and ``overall: "not_run"``. The
    default-mode keys are all present, so a caller that reads ``gate_failures`` sees only
    definite failures and never a not-run part dressed as one.

    NOT A CLOSABILITY VERDICT, in either mode: ``close_work_order`` also enforces gates this
    preview does not evaluate (``tasks_done``, the originating-symptom re-run, the
    default-on ``independent_review`` for types whose post-gate does not name it,
    and a green ``main``). ``overall: "pass"`` here
    means "nothing previewed objects", not "this will close".
    """
    from core.config.database import connect_existing
    from core.gates.change_impact import check_change_impact_affirmed
    from core.work_orders.structural_invariants import (
        check_structure,
        recorded_exception,
    )
    from core.work_orders.structural_invariants import render as _render_structure

    conn = connect_existing(db_path, read_only=True)
    try:
        meta = _lookup_work_order_and_gates(conn, work_order_id)
        if not meta.get("ok"):
            return meta

        outcomes = _preview_gates(
            conn,
            pre_gate=meta["pre_gate"],
            post_gate=meta["post_gate"],
            work_order_id=work_order_id,
            project_id=meta["project_id"],
            planning_root=planning_root,
            db_path=db_path,
            read_planning_dir=read_planning_dir,
        )
        outcomes.append(_preview_ac_gate(conn, work_order_id=work_order_id, db_path=db_path))
        outcomes.append(
            gate_outcome(
                "change_impact_affirmed",
                check_change_impact_affirmed(conn, work_order_id, db_path),
                [],
            )
        )
        _structure = check_structure(work_order_id, db_path=db_path)
        outcomes.append(
            gate_outcome(
                "structural_invariants",
                (
                    [_render_structure(_structure, work_order_id)]
                    if _structure and not recorded_exception(work_order_id, db_path=db_path)
                    else []
                ),
                [],
            )
        )
    finally:
        conn.close()

    outcomes.append(
        gate_outcome(
            "phase",
            [r for r in [transition_refusal(work_order_id, meta.get("wo_status"), "closed")] if r],
            [],
        )
    )
    from .delivery_boundary import read_delivery_boundary

    boundary = read_delivery_boundary(work_order_id, db_path=db_path) or {}
    if boundary.get("checkout_bound"):
        outcomes.append(
            gate_outcome(
                "checkout_binding",
                [],
                ["bound checkout requires an executing Git validation before close"],
            )
        )

    failures = [f for o in outcomes if o["status"] == GATE_FAIL for f in o["failures"]]
    any_not_run = any(o["status"] == GATE_NOT_RUN or o["not_run"] for o in outcomes)
    if failures:
        overall = GATE_FAIL
    elif any_not_run:
        overall = GATE_NOT_RUN
    else:
        overall = GATE_PASS
    meta["checks_run"] = False
    meta["gates"] = outcomes
    meta["gate_failures"] = failures
    meta["gates_not_run"] = [o["gate"] for o in outcomes if o["not_run"]]
    meta["overall"] = overall
    meta["gates_pass"] = overall == GATE_PASS
    return meta


def _ledger_verdict_mismatch(
    ledger: dict[str, Any],
    work_order_id: str,
    *,
    planning_root: Path,
    db_path: Path | None,
) -> str:
    """Note text when the residual-risk ledger came from a DIFFERENT verify run
    than the stored verdict — else an empty string.

    Gap WO 72b19987 task 3. The ledger and the verdict are persisted to two stores
    in sequence, and that window cannot be closed without a cross-store
    transaction, so the pair must at least be DETECTABLE. Carrying the run stamp
    made it *recordable*; this reader is what makes it *detected*. Recording a
    signal nobody consumes leaves the mismatch exactly as invisible as it was —
    the same engine-key-with-no-reader shape this milestone keeps finding.

    Silent (returns "") whenever the comparison cannot be made: an absent stamp on
    either side is a pre-stamp artifact, not evidence of a mismatch. Never raises —
    this decorates an advisory note and must not be able to block a close.
    """
    try:
        ledger_at = ledger.get("verified_at")
        if not isinstance(ledger_at, str) or not ledger_at:
            return ""  # pre-stamp ledger: absence is not a mismatch

        from core.work_orders.artifacts import get_wo_artifact_envelope

        raw, _envelope = get_wo_artifact_envelope(work_order_id, "review_verdict", db_path=db_path)
        if raw is None:
            disk = planning_root / "work-orders" / work_order_id / "review-verdict.json"
            raw = disk.read_text(encoding="utf-8") if disk.is_file() else None
        if not raw:
            return ""
        payload = json.loads(raw)
        # An enveloped artifact carries the verdict as a JSON string in `content`.
        if isinstance(payload, dict) and isinstance(payload.get("content"), str):
            payload = json.loads(payload["content"])
        if not isinstance(payload, dict):
            return ""
        verdict_at = payload.get("completed_at") or payload.get("verified_at")
        if not isinstance(verdict_at, str) or not verdict_at:
            return ""
        if verdict_at == ledger_at:
            return ""
        return (
            " NOTE: this residual-risk list is from a different verify run than the stored"
            f" verdict (ledger {ledger_at}, verdict {verdict_at}) — one of the two writes did"
            " not complete. Re-run `ds work-order verify` so both describe the same run."
        )
    except Exception:
        return ""  # a decoration must never break the note it decorates


def unverified_risk_fields(
    work_order_id: str, *, planning_root: Path, db_path: Path | None
) -> dict[str, Any]:
    """The close-result keys that surface the work order's UNVERIFIED risk ledger.

    Extracted verbatim from ``close_work_order`` so the block can be called, and compared with
    its Rust port, on its own. Never raises: a failed read is reported in
    ``unverified_risks_note``, not swallowed (quality rule 2, caught by this stage's own verify).
    """
    fields: dict[str, Any] = {}
    try:
        from core.work_orders.verify_persist import read_unverified_ledger

        _ledger = read_unverified_ledger(
            work_order_id, planning_root=planning_root, db_path=db_path
        )
        if _ledger and _ledger.get("unreadable"):
            # A ledger that exists but cannot be read is NOT zero residual risk.
            fields["unverified_risks_note"] = (
                f"residual-risk ledger could not be read — {_ledger['unreadable']}."
                " Re-run: ds work-order verify " + work_order_id
            )
        elif _ledger and _ledger.get("unverified"):
            fields["unverified_risks"] = _ledger["unverified"]
            _partial = (
                " The analysis was PARTIAL (diff truncated), so this list may be incomplete."
                if _ledger.get("truncated")
                else ""
            )
            # PAIRING CHECK (gap WO 72b19987 task 3, caught by that WO's own
            # re-verify): the ledger and the verdict are written to two stores in
            # sequence, so a crash between them pairs run N's ledger with run
            # N-1's verdict. Carrying the run stamp made that RECORDABLE — but
            # nothing read it, so "detectable" was latent data and the mismatch
            # stayed as invisible as before. Something has to do the comparing.
            _stale_pair = _ledger_verdict_mismatch(
                _ledger, work_order_id, planning_root=planning_root, db_path=db_path
            )
            fields["unverified_risks_note"] = (
                f"{len(_ledger['unverified'])} worst-case scenario(s) remain UNVERIFIED for"
                f" this work order — residual risk recorded, not resolved.{_partial}{_stale_pair}"
            )
    except Exception as exc:  # noqa: BLE001 - surfacing must not block the close
        # But it must not vanish either: a failed read is reported, not swallowed
        # (quality rule 2, caught by this stage's own verify).
        fields["unverified_risks_note"] = (
            f"residual-risk ledger surfacing failed: {type(exc).__name__}: {str(exc)[:200]}"
        )
    return fields


def criteria_report_for(conn: Any, work_order_id: str) -> dict[str, Any]:
    """How much of this work order's criteria rest on computation, and how much on reading.

    Extracted verbatim from ``close_work_order``; ``{}`` when the report cannot be made.
    """
    try:
        from core.gates.deterministic_evidence import acceptance_criteria_determinism
        from core.work_orders.close_gates import _read_wo_tasks

        return acceptance_criteria_determinism(_read_wo_tasks(conn, work_order_id))
    except Exception:
        return {}


def criteria_result_fields(criteria_report: dict[str, Any]) -> dict[str, Any]:
    """The close-result keys a criteria report adds (none when every criterion is executable)."""
    fields: dict[str, Any] = {}
    if criteria_report.get("prose_only"):
        fields["prose_only_criteria"] = criteria_report["prose_only"]
        fields["criteria_coverage"] = criteria_report.get("coverage")
    return fields


def waive_unreviewable_review(
    failures: list[str], *, work_order_id: str, skip_verify: bool
) -> tuple[list[str], list[str]]:
    """Apply --skip-verify to gate failures. Returns (remaining, waived).

    UNREVIEWABLE ONLY, and the distinction is the whole point. An unreviewable verdict is
    not a judgment -- it is the provider reporting it could not produce one -- so waiving it
    withholds certification without asserting the work is sound. A verdict that FAILED on
    substance is a finding about the work; waiving that would be the false-done the gate
    exists to prevent, and it still requires --force, a louder and separately recorded act.

    Matching is case-INSENSITIVE: close_gates emits "unreviewable" in the grader-failure
    path and "UNREVIEWABLE" in the incomplete-record path. A case-sensitive predicate waived
    the first and left the second reaching for --force, which is the defect in a new place.

    A separate function rather than an inline block because inline, the only way to test it
    was to copy the predicate into the test -- and a test of its own copy proves nothing
    about the branch that ships.
    """
    if not skip_verify or not failures:
        return failures, []
    waived = [
        f
        for f in failures
        if str(f).startswith("independent_review") and "unreviewable" in str(f).lower()
    ]
    if not waived:
        return failures, []
    remaining = [f for f in failures if f not in waived]
    return remaining, waived


def waive_stored_unreviewable_verdict(
    failures: list[str], *, ac_failures: list[str], escalated: bool
) -> tuple[list[str], list[str]]:
    """Waive an UNREVIEWABLE verdict read back from storage. Returns (remaining, waived).

    The inline-verify waiver in ``close_work_order`` applies only in the call that ran
    verify. A verdict stored by an earlier call (a close that was blocked on something
    else, then ``affirm-impact``, then close again) is fresh, so verify is not re-run and
    that waiver never fires -- the second close refused the very verdict the first had
    waived. This applies the same rule to the stored one: the provider reporting that it
    could not produce a judgment withholds certification without asserting the work is
    wrong, so it is waived when every acceptance criterion passes.

    What it must NOT touch: a stale verdict, a verdict that failed on substance, an
    incomplete record, any other gate -- those are findings or tripwires, not a missing
    judgment -- and an escalated work order, whose re-close demands a genuine passing
    review. Only a failure opening with ``UNREVIEWABLE_VERDICT_PREFIX`` (what the gate
    emits for ``unreviewable: true``) is waived.
    """
    if ac_failures or escalated:
        return failures, []
    waived = [f for f in failures if str(f).startswith(UNREVIEWABLE_VERDICT_PREFIX)]
    if not waived:
        return failures, []
    return [f for f in failures if f not in waived], waived


def stored_unreviewable_warning(waived: list[str]) -> str:
    """The ``verify_warning`` a close carries after waiving a STORED unreviewable verdict.

    A function of its own so a port can be compared with it directly rather than through a
    whole close.
    """
    return (
        "independent review unreviewable (stored verdict): no judgment was produced,"
        " so this close is NOT certified by a review -- "
        + str(waived[0])[len(UNREVIEWABLE_VERDICT_PREFIX) :].strip()[:300]
    )


def closability(
    *,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
    planning_root: Path | None = None,
) -> tuple[bool, list[str]]:
    """Whether this work order would close, and why not. THE supported read.

    Returns ``(can_close, reasons)``. ``reasons`` is empty exactly when ``can_close``.

    WHY THIS EXISTS RATHER THAN LETTING CALLERS READ THE DICT. Every surface that wanted a
    yes/no answer re-derived it from ``check_close_gates``'s dict, and a caller that mis-keys
    that dict gets ``None`` -- which is falsy, so a wrong key reads as "no failures". That
    happened repeatedly: a survey looked for ``result["gates"]`` (the real keys are
    ``gates_pass`` and ``gate_failures``), found nothing to inspect, and reported thirteen
    work orders CLOSABLE when every one of them was blocked on ``independent_review``. The
    operator was told work could be closed, twice, and it could not.

    The dict is still there and still correct -- the shape was documented accurately the
    whole time. The defect is that answering a yes/no question through a dict lookup makes
    the permissive answer the DEFAULT for any mistake. A tuple cannot be mis-keyed, and an
    unpacking error is immediate and loud rather than silently optimistic.

    A work order that cannot be read at all is NOT closable, and says so: "not found" is a
    refusal to answer, never a pass.
    """
    result = check_close_gates(
        work_order_id=work_order_id,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
        planning_root=planning_root,
    )
    if not result.get("ok"):
        return False, [str(result.get("error") or "closability could not be determined")]
    failures = [str(f) for f in (result.get("gate_failures") or [])]
    passed = bool(result.get("gates_pass"))
    if passed and failures:
        # The two fields disagree. Report NOT closable: a preview that contradicts itself is
        # not evidence of a pass, and the whole point of this function is that ambiguity
        # never resolves to yes.
        return False, [
            "gates_pass=True while gate_failures is non-empty -- the preview contradicts"
            " itself; treating as NOT closable",
            *failures,
        ]
    if not passed and not failures:
        return False, [
            "gates_pass=False with no stated failure -- the preview refused without a"
            " reason; treating as NOT closable"
        ]
    return passed, failures


def project_repo_root(project_id: str | None, *, db_path: Path | None = None) -> Path | None:
    """The checkout a project's work actually lands in, or None.

    A work order belongs to a project and projects are not this repo. Closing another
    project's work order against Dream Studio's CI answers a question nobody asked --
    the same ruling already in force for close gates generally: they run the WORK'S repo
    checks, never this one's.
    """
    if not project_id:
        return None
    import sqlite3

    if db_path is None:
        return None
    try:
        conn = connect_read_only(db_path)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT project_path FROM business_projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not row or not row[0]:
        return None
    candidate = Path(str(row[0]))
    # A path that is not a checkout cannot have a default branch to be red, and asking
    # about one is how a test in a tmp directory ends up consulting GitHub.
    return candidate if (candidate / ".git").exists() else None


def main_ci_blocks_close(source_root: Path, *, force: bool = False) -> dict | None:
    """The red-main state blocking this close, or None.

    Takes the repository the WORK lands in, which is the project's checkout and not
    necessarily this one.

    MAIN MUST BE GREEN before a work order is done. This was read here already, and
    already live -- `max_age_seconds=0`, because declaring work done is the one
    high-consequence moment that must not be told about main by a cache. It was simply
    attached to the RESULT, after the row had been written, as an advisory an operator
    might notice. Three times in one day a work order's own merge put main red and the
    work was closed anyway.

    UNKNOWN DOES NOT BLOCK. An absent `gh`, a rate limit, or a run nobody has started yet
    all read unknown, and an unreadable answer is unknown too. Blocking there would make
    closing depend on network weather, and a check nobody can satisfy is bypassed by habit
    until it means nothing. Only a KNOWN failure blocks.

    `force` bypasses it, because closing over a red main someone else caused is legitimate
    and should not require editing code; the bypass is recorded as a `gate.bypassed` event
    like every other.
    """
    if force:
        return None
    try:
        from core.health.main_ci import main_ci_status

        state = main_ci_status(repo_root=source_root, max_age_seconds=0) or {}
    except Exception:
        return None  # unreadable is unknown, and unknown does not block
    return state if state.get("status") == "failure" else None


def close_on_operator_message(
    *,
    work_order_id: str,
    message: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
    force: bool = False,
    skip_verify: bool = False,
    reason_kind: str | None = None,
    owner_answer: str | None = None,
) -> dict[str, Any]:
    """Close because the operator said so, and record the words they used.

    This does not convene a grader, does not walk the phase chain, and does not mark
    open tasks done. A task that was not finished stays unfinished. The close event
    carries ``operator_message`` and ``forced: false``, so a later reader can tell
    this from a gate close and from ``--force``.

    A CLOSE WITH NO GATE NEEDS THE OPERATOR, FOR THIS WORK ORDER AND THIS REASON. The words are
    not themselves proof the operator spoke: any caller can supply them. So the close refuses
    unless it names one of ``CLOSE_REASON_KINDS`` (``duplicate``, ``already-concluded``,
    ``superseded-by-operator-decision``) AND the operator has authorised it, either by a grant
    they recorded for this work order and kind (``ds work-order grant-close``) or by signing off
    this exact message (``owner_answer``, an answered ``message_close`` challenge). Neither is
    something the caller can supply: the grant is looked up here, the sign-off is consumed here.
    A message close is never an independently verified close, and says so.
    """
    from .close_grant import GRANT_COMMAND
    from .close_grant import consume as consume_grant
    from .owner_challenge import CLOSE_REASON_KINDS
    from .owner_challenge import consume as consume_signoff

    words = message.strip()
    if not words:
        return {"ok": False, "error": "An operator close needs the operator's message."}
    if force or skip_verify:
        return {
            "ok": False,
            "error": "An operator message close does not combine with --force or --skip-verify.",
        }
    if reason_kind not in CLOSE_REASON_KINDS:
        return {
            "ok": False,
            "error": (
                "A message close names why it closes without a gate: --reason-kind must be one of"
                f" {', '.join(CLOSE_REASON_KINDS)}"
                + (f", not {reason_kind!r}" if reason_kind else "")
                + ". Work that is done but unverified is closed by a launched verifier:"
                f" `ds work-order verify-run {work_order_id}`"
            ),
        }

    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT title, project_id, milestone_id, status FROM business_work_orders"
            " WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": f"Work order not found: {work_order_id}"}
        title, project_id, milestone_id, current = row
        if current in TERMINAL_WO_STATUSES:
            return {
                "ok": False,
                "error": (
                    f"Work order {work_order_id} is {current}, which is terminal."
                    " Delete it if it should not be here."
                ),
                "status": current,
            }

        finished_task_statuses = TASK_DONE_STATUSES + TASK_ABANDONED_STATUSES
        open_tasks = conn.execute(
            "SELECT COUNT(*) FROM business_tasks WHERE work_order_id = ?"
            f" AND status NOT IN ({sql_placeholders(finished_task_statuses)})",
            (work_order_id, *finished_task_statuses),
        ).fetchone()[0]

        # THE OPERATOR AUTHORISES FIRST, BEFORE ANYTHING IS WRITTEN. A sign-off is for this exact
        # message and kind; a grant is for this work order and kind. Each is spent here, once.
        if owner_answer:
            _auth = consume_signoff(
                owner_answer,
                work_order_id=work_order_id,
                act="message_close",
                db_path=db_path,
                reason=words,
                reason_kind=reason_kind,
            )
            _authority = {
                "signoff": _auth.get("answer"),
                "signed_off_by": _auth.get("answered_by"),
                "signed_off_via": _auth.get("answered_via"),
            }
        else:
            _auth = consume_grant(work_order_id, reason_kind, db_path=db_path)
            _authority = {
                "grant_id": _auth.get("grant_id"),
                "granted_by": _auth.get("granted_by"),
                "granted_via": _auth.get("granted_via"),
            }
        if not _auth["ok"]:
            return {
                "ok": False,
                "error": f"A message close needs the operator: {_auth['error']}",
                "work_order_id": work_order_id,
                "reason_kind": reason_kind,
                "grant_command": GRANT_COMMAND.replace("<work_order_id>", work_order_id).replace(
                    "<kind>", reason_kind
                ),
                "signoff_command": (
                    f"ds work-order challenge {work_order_id} --message-close --reason-kind"
                    f' {reason_kind} --reason "<this message>"'
                ),
            }

        now = datetime.now(UTC).isoformat()
        landed = conn.execute(
            "UPDATE business_work_orders"
            " SET status = ?, closed_at = ?, updated_at = ?, last_updated_at = ?"
            " WHERE work_order_id = ? AND status = ?",
            (
                status_for("work_order.closed", work_order=True),
                now,
                now,
                now,
                work_order_id,
                current,
            ),
        ).rowcount
        if not landed:
            return {
                "ok": False,
                "error": f"Work order {work_order_id} changed phase while closing.",
                "status": current,
            }

        from core.work_orders.mutations import _record_operator_words

        artifact_error = _record_operator_words(
            conn,
            work_order_id,
            instance_key="close",
            body={
                "decision": "close",
                "message": words,
                "reason_kind": reason_kind,
                **_authority,
                "independently_verified": False,
                "from_status": current,
                "recorded_at": now,
            },
        )

    event_write_error = None
    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        _spool_writer.write_event(
            CanonicalEventEnvelope(
                event_type="work_order.closed",
                session_id=None,
                payload={
                    "work_order_id": work_order_id,
                    "title": title,
                    "project_id": project_id,
                    "forced": False,
                    "operator_message": words,
                    "reason_kind": reason_kind,
                    **_authority,
                    # No check, review or verifier ran: this close is the operator's word.
                    "independently_verified": False,
                    "closed_by_run": current_run(),
                    "from_status": current,
                },
                timestamp=now,
                severity="info",
                trace={
                    "domain": "sdlc",
                    "work_order_id": work_order_id,
                    "milestone_id": milestone_id,
                    "project_id": project_id,
                    "attribution_status": "fully_attributed",
                    **author_trace(),
                },
            ).to_dict()
        )
    except Exception as exc:  # noqa: BLE001 - report the spool failure; do not pretend it landed
        event_write_error = f"{type(exc).__name__}: {exc}"[:200]

    return {
        "ok": event_write_error is None,
        "work_order_id": work_order_id,
        "title": title,
        "status": "closed",
        "forced": False,
        "operator_message": words,
        "reason_kind": reason_kind,
        **_authority,
        "independently_verified": False,
        "tasks_left_open": open_tasks,
        "from_status": current,
        "graders_convened": False,
        **({"artifact_error": artifact_error} if artifact_error else {}),
        **({"event_write_error": event_write_error} if event_write_error else {}),
    }


def refresh_stale_review(
    ir_ok: bool,
    ir_reason: str | None,
    *,
    force: bool,
    run_gate: Callable[[], tuple[bool, str | None]],
    verify: Callable[[], Any],
    meta: dict[str, Any],
) -> tuple[bool, str | None]:
    """Re-verify when, and only when, the independent-review verdict is STALE; re-check the gate.

    A stale verdict is recoverable, so recover it rather than stopping.

    Staleness means commits landed after the verdict was produced -- the NORMAL state of a
    work order whose own fixes are still landing. It was a hard block, so the loop halted
    and asked a human to run a command the system could run itself. Measured: three closes
    blocked on nothing but staleness, each needing a manual `work-order verify`, and one
    acquired new commits again while that verify ran.

    This is the escalation-altitude rule: interrupt the operator for DECISIONS, never for
    bookkeeping the system can redo. If the fresh verdict still fails, THAT failure is
    returned and the close still blocks: this heals a stale artifact, it never converts a
    failing review into a passing one. A missing or unenveloped verdict is not stale, so it
    is not re-verified (that would manufacture a certification the operator is meant to
    obtain deliberately), and a forced close does not spend minutes re-verifying something
    it is bypassing. A refresh that itself errors is recorded on ``meta`` and the original
    gate failure is returned, never a silent pass.
    """
    if ir_ok or "verdict is stale" not in (ir_reason or "") or force:
        return ir_ok, ir_reason
    try:
        verify()
        ir_ok, ir_reason = run_gate()
        meta["independent_review_refreshed"] = True
    except Exception as exc:  # noqa: BLE001 - a failed self-heal must not mask the gate
        meta["independent_review_refresh_error"] = f"{type(exc).__name__}: {exc}"[:200]
    return ir_ok, ir_reason


def close_work_order(
    *,
    work_order_id: str,
    force: bool = False,
    skip_verify: bool = False,
    source_root: Path,
    dream_studio_home: Path | None = None,
    planning_root: Path | None = None,
    actor: str | None = None,
    operator_message: str | None = None,
    owner_answer: str | None = None,
    require_owner_answer: bool = False,
    reason_kind: str | None = None,
) -> dict[str, Any]:
    """Close a work order: evaluate gates, mutate status, emit spool events.

    ``require_owner_answer`` (the CLI sets it) makes ``force`` need an owner-answered
    challenge naming exactly the gates skipped (``core.work_orders.owner_challenge``);
    ``owner_answer`` is its id. Off by default so programmatic callers keep their behaviour.

    ``actor``, when given, is an MCP client's name (see integrations.mcp.tools) --
    NOT a session_id (see start_task's docstring in mutations.py for why). Lands in
    each emitted event's ``trace.mcp_client``; a terminal/CLI caller passes nothing
    and the key stays absent.

    On gate failure without ``force=True``, returns:

        {"ok": False, "error": "Gate check failed", "failures": [...]}

    On unknown WO:

        {"ok": False, "error": "Work order not found: <id>"}

    On success:

        {
            "ok": True,
            "work_order_id": str,
            "title": str,
            "status": "closed",
            "forced": bool,
            "bypassed_gates": list[str],   # populated when force=True
            "acceptance_criteria": str | absent,  # "not evaluated" on a forced close
            "verify_warning": str | absent,  # inline verify was unreviewable (no commits)
            "next_work_order": {...} | absent,
            "next_command": str | absent,
            "milestone_complete": True | absent,
            "milestone_id": str | absent,
        }
    """

    if operator_message is not None:
        return close_on_operator_message(
            work_order_id=work_order_id,
            message=operator_message,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            force=force,
            skip_verify=skip_verify,
            reason_kind=reason_kind,
            owner_answer=owner_answer,
        )

    p_root = planning_root or Path.cwd() / ".planning"
    db_path = _require_db(source_root, dream_studio_home)

    # A missing bound checkout must fail before a test, review, or boundary stamp can
    # silently fall back to Dream Studio's own source checkout.
    from .project_roots import checkout_binding_error

    binding_error = checkout_binding_error(work_order_id, db_path)
    if binding_error:
        return {"ok": False, "error": binding_error, "work_order_id": work_order_id}

    # CLOSED COMES AFTER PUSHED, AND --force DOES NOT CHANGE THAT. A work order closes from
    # `pushed` (its CI met no issue) or `ci_issues` (the issues were fixed), and from
    # nowhere else. This used to close from any status, so `in_progress -> closed` was one
    # command and review and CI were steps a work order could simply not take.
    # Force waives GATES -- a judgment about criteria, recorded as gate.bypassed -- and the
    # phase is not a gate: it is a fact about where the work is. Checked before anything
    # below writes, so a refused close leaves no boundary stamp or ownership claim behind.
    with _connect(db_path) as _conn:
        _row = _conn.execute(
            "SELECT status FROM business_work_orders WHERE work_order_id = ?", (work_order_id,)
        ).fetchone()
    if _row is not None:
        _refusal = transition_refusal(work_order_id, _row[0], "closed")
        if _refusal:
            return {"ok": False, "error": _refusal, "status": _row[0], "phase_refused": True}

    # T1: Auto-verify — if the independent_review gate applies and no verdict file
    # exists yet, run verify inline before the gate evaluation so operators don't
    # need to call `ds work-order verify` separately.
    _verify_result: dict[str, Any] | None = None
    _verify_ran = False

    # WO-BOUNDARY-OPEN-END: pin the boundary's end BEFORE anything grades this work order.
    #
    # THE ORDERING IS THE WHOLE POINT, and the first cut got it wrong. The stamp sat after
    # the status mutation, ~300 lines below the auto-verify -- so the verify that GATES
    # this close still graded an unbounded `<start>..HEAD` range, which is the exact
    # failure mode this work order exists to remove. Its own independent review caught it:
    # "close runs verify (:234) long before it stamps (:528)".
    #
    # Stamping here means the range is `<start>..<the commit the work finished at>` for
    # the gating verify, for any re-verify, and for every later read of the boundary.
    #
    # An explicitly bound checkout must pin its end before close can certify it.
    # Legacy unbound work orders retain the earlier best-effort behavior.
    # TWO INDEPENDENT OPERATIONS, TWO TRY BLOCKS. They shared one, so a boundary pin that
    # raised skipped the ownership record entirely -- and the two are not related: one
    # narrows the window, the other claims the commits inside it.
    #
    # AND THE FAILURES ARE REPORTED. The comment above already promised that a boundary
    # which cannot be pinned "keeps its open range AND says so", while the code said
    # nothing at all: `except Exception: pass`. Best-effort means the close proceeds, not
    # that the operator is left to discover an unattributed work order later, from a
    # verify that grades the wrong range. mark_task_done already reports its equivalent
    # failure as `commit_ownership_error`; close was the site that stayed quiet.
    _bookkeeping_errors: dict[str, str] = {}
    try:
        from .delivery_boundary import record_delivery_boundary_end
        from .verify_executor import resolve_project_root

        _end_result = record_delivery_boundary_end(
            work_order_id,
            repo_root=resolve_project_root(work_order_id, db_path),
            db_path=db_path,
        )
        if _end_result.get("recorded") is False or _end_result.get("end_recorded") is False:
            _bookkeeping_errors["delivery_boundary_error"] = (
                _end_result.get("reason")
                or _end_result.get("end_record_error")
                or "end stamp failed"
            )[:200]
    except Exception as _exc:  # noqa: BLE001 - closing must not fail on bookkeeping
        _bookkeeping_errors["delivery_boundary_error"] = f"{type(_exc).__name__}: {_exc}"[:200]

    from .delivery_boundary import read_delivery_boundary

    _close_boundary = read_delivery_boundary(work_order_id, db_path=db_path) or {}
    binding_error = checkout_binding_error(work_order_id, db_path)
    if binding_error:
        return {"ok": False, "error": binding_error, "work_order_id": work_order_id}
    if _close_boundary.get("checkout_bound") and "delivery_boundary_error" in _bookkeeping_errors:
        return {
            "ok": False,
            "error": "bound checkout end commit could not be recorded",
            "detail": _bookkeeping_errors["delivery_boundary_error"],
            "work_order_id": work_order_id,
        }

    # WO 80c0e61b: claim the commits, so a later reader can tell this work order's work
    # from a branch neighbour's. Pinning the end alone narrows the WINDOW; only per-commit
    # ownership survives two work orders sharing one.
    try:
        from .range_attribution import record_commit_ownership
        from .verify_executor import resolve_project_root

        record_commit_ownership(
            work_order_id,
            repo_root=resolve_project_root(work_order_id, db_path),
            db_path=db_path,
        )
    except Exception as _exc:  # noqa: BLE001 - closing must not fail on bookkeeping
        _bookkeeping_errors["commit_ownership_error"] = f"{type(_exc).__name__}: {_exc}"[:200]

    # BOOKKEEPING FAILURES TRAVEL WITH EVERY EXIT, not only the successful one.
    # `_bookkeeping_errors` was merged into the success result ~400 lines below and five
    # returns sit in between -- including `if gate_failures and not force`, the NORMAL
    # blocked-close outcome. So an unpinned boundary or unrecorded ownership was reported
    # only on a close that had already succeeded: the case where it matters least. The
    # test meant to cover this passed force=True to get past the gates, which is the one
    # path that already worked (WO b302834b task cb64fa0a).
    with _connect(db_path) as _pre_conn:
        _pre_meta = _lookup_work_order_and_gates(_pre_conn, work_order_id)
    if not _pre_meta.get("ok"):
        return {**_pre_meta, **_bookkeeping_errors}

    _post_gate_str = _pre_meta.get("post_gate") or ""
    _ir_in_post = "independent_review" in [
        g.strip() for g in _post_gate_str.split("|") if g.strip()
    ]
    # WO-GRADER-ADVERSARIAL (operator directive 2026-08-18: capabilities fire on
    # relevance, asking optional): independent review is DEFAULT-ON for every WO
    # type except documentation — previously it ran only for types whose post-gate
    # named independent_review, so most code WOs closed with zero review. Opting
    # out requires the explicit skip_verify flag and is recorded as a gate bypass.
    _verify_default_on = not is_verification_exempt(_pre_meta.get("type_id"))
    if _ir_in_post or _verify_default_on:
        # WO-FILESDB-C2: a verdict may live in the authority (DB) or on the .planning
        # disk fallback — check both before triggering an inline re-verify.
        from core.work_orders.artifacts import has_wo_artifact as _has_verdict

        _verdict_path = p_root / "work-orders" / work_order_id / "review-verdict.json"
        _verdict_exists = (
            _has_verdict(work_order_id, "review_verdict", db_path=db_path)
            or _verdict_path.is_file()
        )
        # A FORCED CLOSE DOES NOT CONVENE A REVIEW IT WILL OVERRIDE.
        #
        # `force` and `skip_verify` were independent, so `--force` fell through to the
        # inline verify below -- which spawns the LLM graders and BLOCKS on them.
        # Found by running it and watching rather than reasoning about it: the stack
        # under a stalled forced close is close_work_order -> verify_work_order ->
        # _run_graders_parallel -> subprocess.communicate. Measured: one forced close
        # exceeded 600 seconds, and the most recent verdict in the live authority is
        # `unreviewable` because `claude --print` timed out after 360s x 6 retries.
        #
        # Safe because it changes only whether the review is CONVENED, not whether it
        # is REQUIRED: `independent_review` is non-bypassable for an escalated work
        # order, so an escalated WO with no verdict still fails the gate and still
        # cannot be forced. What stops is paying 10 minutes to generate a verdict the
        # force flag was always going to discard.
        if not _verdict_exists and (skip_verify or force):
            # The escape hatch works — and leaves a mark (WO-BYPASS-TELEMETRY).
            from core.gates.bypass_event import record_gate_bypass

            record_gate_bypass(
                "independent_review",
                f"skip_verify: close of {work_order_id} proceeded without independent review",
                extra={"work_order_id": work_order_id},
            )
        elif not _verdict_exists:
            # Deferred import: verify.py is a sibling module; deferring keeps the
            # import tree symmetrical with the other lazy imports in this module
            # and avoids any future circular-import risk if verify gains a close
            # dependency (e.g. for gap WO registration callbacks).
            from core.work_orders.verify import verify_work_order as _verify_wo

            try:
                _verify_result = _verify_wo(
                    work_order_id=work_order_id,
                    source_root=source_root,
                    dream_studio_home=dream_studio_home,
                    planning_root=p_root,
                )
            except Exception as exc:
                return {
                    **_bookkeeping_errors,
                    "ok": False,
                    "error": f"Auto-verify raised an exception: {exc}",
                }
            if _verify_result.get("ok"):
                _verify_ran = True
            else:
                # WO-GRADER-ADVERSARIAL: verify could not run at all (e.g. the WO
                # has no tasks). Do NOT hard-fail the close with an opaque verify
                # error — fall through so the gates report the ACTUAL failures
                # (missing verdict, tasks_done, executable_ac), which are the
                # actionable ones. _verify_ran stays False so the unreviewable/
                # gaps bypasses below cannot misfire on a non-verdict.
                _verify_result = None

    # Gaps exist when verify ran and returned passed=False with spawned remediation WOs.
    _has_gaps = (
        _verify_ran
        and _verify_result is not None
        and not _verify_result.get("passed")
        and bool(_verify_result.get("spawned_work_orders"))
    )
    _project_id_for_autostart = _pre_meta.get("project_id")

    # T2: Flush any pending task.completed events into the read model BEFORE we read
    # task statuses for the tasks_done gate below. mark_task_done already ticks inline
    # (WO-TASKDONE-SYNC), but an externally-marked task — or a crash between the spool
    # emit and the inline tick — could leave business_tasks behind. sync_tick never
    # raises, so a transient projection failure degrades to the daemon's next cycle.
    try:
        from core.projections.runner import sync_tick as _sync_tick

        _sync_tick()
    except Exception:
        pass

    with _connect(db_path) as conn:
        meta = _lookup_work_order_and_gates(conn, work_order_id)
        if not meta.get("ok"):
            return {**meta, **_bookkeeping_errors}

        project_id = meta["project_id"]
        wo_milestone_id = meta["milestone_id"]
        title = meta["title"]

        gate_failures = _evaluate_gates(
            conn,
            pre_gate=meta["pre_gate"],
            post_gate=meta["post_gate"],
            work_order_id=work_order_id,
            project_id=project_id,
            planning_root=p_root,
            db_path=db_path,
        )

        # --skip-verify HAS TO REACH THE POST-GATE PATH TOO. It guarded only the
        # default-on review below, so for every work order type whose declared post_gate
        # IS independent_review (infrastructure among them) the flag was inert -- and that
        # is the population an operator reaches for it with. Measured 2026-09-08: four
        # work orders whose graders had all returned "You've hit your session limit"
        # refused --skip-verify and closed only under --force, which bypasses every gate
        # at once instead of the one that could not run.
        #
        # UNREVIEWABLE ONLY. A verdict that FAILED on substance is a finding about the
        # work, and waiving it here would be the false-done this gate exists to prevent;
        # that still requires --force, which is a louder and separately recorded act. An
        # unreviewable verdict is not a judgment at all -- it is the provider reporting it
        # could not produce one -- so skipping it withholds certification without
        # asserting the work is wrong.
        gate_failures, _waived = waive_unreviewable_review(
            gate_failures, work_order_id=work_order_id, skip_verify=skip_verify
        )
        if _waived:
            from core.gates.bypass_event import record_gate_bypass

            for _reason in _waived:
                record_gate_bypass(
                    "independent_review",
                    f"skip_verify: close of {work_order_id} waived an UNREVIEWABLE"
                    f" verdict (no judgment was produced) -- {str(_reason)[:300]}",
                    extra={"work_order_id": work_order_id, "waived": "unreviewable"},
                )

        # WO-GRADER-ADVERSARIAL: the independent_review gate applies to every
        # non-exempt WO type, not only those whose type post-gate names it —
        # previously api_endpoint/ui/saas/pipeline WOs closed with zero review.
        # skip_verify (recorded as a gate bypass above) waives it for this close;
        # the unreviewable+AC and gaps bypasses below keep their existing semantics.
        if _verify_default_on and not _ir_in_post and not skip_verify:
            from .close_gates import run_gate_check as _run_ir_gate
            from .verify_main import verify_work_order as _verify_wo

            _ir_ok, _ir_reason = _run_ir_gate(
                "independent_review",
                planning_root=p_root,
                work_order_id=work_order_id,
                project_id=project_id,
                conn=conn,
                db_path=db_path,
            )
            # A STALE VERDICT IS RECOVERABLE, SO RECOVER IT RATHER THAN STOPPING.
            #
            # Staleness means commits landed after the verdict was produced -- which is
            # the NORMAL state of a work order whose own fixes are still landing. It was
            # a hard block, so the loop halted and asked a human to run a command the
            # system could run itself. Measured this session: three closes blocked on
            # nothing but staleness, each needing a manual `work-order verify`, and one of
            # them acquired new commits again while that verify ran.
            #
            # This is the escalation-altitude rule: interrupt the operator for DECISIONS,
            # never for bookkeeping the system can redo. A re-verify is exactly that --
            # deterministic, already implemented, and now retried up to 20 times against a
            # flaky provider. If the fresh verdict still fails, THAT failure is reported
            # and the close still blocks: this heals a stale artifact, it never converts a
            # failing review into a passing one.
            _ir_ok, _ir_reason = refresh_stale_review(
                _ir_ok,
                _ir_reason,
                force=force,
                run_gate=lambda: _run_ir_gate(
                    "independent_review",
                    planning_root=p_root,
                    work_order_id=work_order_id,
                    project_id=project_id,
                    conn=conn,
                    db_path=db_path,
                ),
                verify=lambda: _verify_wo(
                    work_order_id=work_order_id,
                    source_root=source_root,
                    dream_studio_home=dream_studio_home,
                ),
                meta=meta,
            )

            if not _ir_ok:
                gate_failures.append(_ir_reason)

        # Always-on AC gate: run all executable checks across every task.
        # Runs regardless of WO type; additional to (not replacing) the existing gates.
        # WO-DETERMINISTIC-FIRST: how much of this close rests on computation, and how
        # much on reading. Computed here because `conn` is live and the AC gate below
        # reads the same tasks. A REPORT, never a block — some claims genuinely cannot
        # be computed (a design judgement, an operator attestation), and a gate that
        # demands the impossible is a gate people route around. What it makes visible is
        # whether prose-only was a CHOICE.
        _criteria_report = criteria_report_for(conn, work_order_id)

        _ac_stats: dict[str, Any] = {}
        if force:
            # A FORCED CLOSE DOES NOT PAY FOR AN ANSWER IT HAS ALREADY OVERRIDDEN.
            # This gate executes the work order's TEST-CHECK node ids -- real pytest
            # runs -- and it ran BEFORE the force check, so `--force` skipped the
            # verdict and not the work. Measured 2026-09-21: a single forced close
            # timed out at 600 seconds, which is a force that nobody can use.
            #
            # Recorded as NOT EVALUATED rather than as a pass. "I did not look" and
            # "there was nothing" have different remedies, and collapsing them is how
            # a gate starts passing for the wrong reason.
            ac_failures = []
            _ac_stats["skipped"] = "forced close: acceptance criteria not evaluated"
        else:
            ac_failures = _run_ac_gate(
                conn, work_order_id=work_order_id, db_path=db_path, stats=_ac_stats
            )
        gate_failures.extend(ac_failures)

        # Re-run the originating symptom SQL-CHECK (if captured at registration).
        # A still-failing symptom means the fix never landed — block close unless forced.
        # WO-CI-COMPLETENESS: the checks are also surfaced VERBATIM with their live
        # results (symptom_checks in the result dict, incl. a trivially_true flag for
        # FROM-less SQL) so a decorative symptom is visible to the operator at close.
        _orig_symptom = meta.get("originating_symptom")
        _symptom_checks: list[dict[str, Any]] = []
        if _orig_symptom:
            # THE WORK ORDER'S OWN REPOSITORY, for the check AND for the detail shown
            # beside it. This call used to pass no root, so a symptom TEST-CHECK ran
            # with pytest in whatever directory ds was started in, in a project that
            # declares its own runner (.dream-studio/standards.yml): exit 1 whatever the
            # code did, and the only way out was --force. The detail call below already
            # resolved the root, so the gate and the evidence disagreed about where the
            # work order lives.
            from .verify_executor import resolve_project_root as _rpr

            _symptom_root = _rpr(work_order_id, db_path) or source_root
            _sym_failure = _check_originating_symptom(
                _orig_symptom, db_path, project_root=_symptom_root
            )
            if _sym_failure:
                gate_failures.append(_sym_failure)
            elif not symptom_has_executable_check(_orig_symptom):
                # A SATISFIED SYMPTOM AND AN UNCHECKED ONE MUST NOT LOOK ALIKE. A defect
                # work order may legitimately carry no executable symptom -- a code defect
                # often has no authority data signature, and a fabricated check is worse
                # than none: two work orders were made permanently unclosable by SQL that
                # could never return a truthy value. So prose passes, but silently passing
                # would mean "the symptom passed" reads as both "the root cause is fixed"
                # and "nobody checked", which is the ambiguity this whole registry exists
                # to end. Recorded on the result rather than blocking.
                _bookkeeping_errors["symptom_not_executable"] = (
                    "the originating symptom carries no SQL-CHECK or TEST-CHECK, so this"
                    " close rested on no executable root-cause evidence"
                )
            try:
                from .close_gates import symptom_check_detail

                _symptom_checks = symptom_check_detail(
                    _orig_symptom,
                    db_path,
                    work_order_id=work_order_id,
                    project_root=_symptom_root,
                    title=title,
                )
            except Exception:
                _symptom_checks = []

        # T1: Task-completeness gate — NOTHING LEFT HANGING. See _check_tasks_done
        # for the full rationale (extracted verbatim; called here where the inline
        # block used to sit). This failure is NOT subject to the independent_review
        # bypass below — it always blocks unless forced, and a forced close records
        # it via the gate.bypassed path.
        gate_failures.extend(_check_tasks_done(conn, work_order_id))

        # WO-WO-LIFECYCLE-SURFACE: THE TWO STRUCTURAL INVARIANTS. Operator ruling — a work
        # order should ALWAYS have multiple tasks; a milestone should ALWAYS have more than
        # one work order. Measured 2026-08-28 against THIS gate's own counting — every task,
        # every sibling, not just the open ones: of 128 open work orders, 49 carry one task
        # or none and 4 sit in a milestone with no sibling. 52 distinct work orders would be
        # refused. Nothing had ever refused one.
        #
        # Refused HERE and not at creation or start. A work order has zero tasks when it is
        # created and often still has zero when it is started — the authoring path decomposes only
        # the first work order of the first milestone and the rest "get tasks when they are
        # started". Close is the first moment the count is a fact rather than a not-yet: it
        # is where "this work order is done" gets claimed, and one task is a claim about a
        # unit that was mis-sized.
        #
        # The escape is a recorded reason (`--accept-structure`), not `--force`, which
        # bypasses every gate at once and records no reasoning about this one.
        from core.work_orders.structural_invariants import (
            check_structure,
            recorded_exception,
        )
        from core.work_orders.structural_invariants import render as _render_structure

        _structure = check_structure(work_order_id, db_path=db_path)
        if _structure and not recorded_exception(work_order_id, db_path=db_path):
            gate_failures.append(_render_structure(_structure, work_order_id))

        # R5 T1: change-impact affirmation — a WO created on/after the cutover must record
        # an impact affirmation (auth/contract/migration/changelog) before close. Universal
        # and WO-type agnostic; pre-cutover WOs are grandfathered. Like tasks_done it is not
        # subject to the independent_review bypass; a forced close records a gate.bypassed.
        # See CLAUDE.md's Code History & Impact Guardrail.
        from core.gates.change_impact import check_change_impact_affirmed

        gate_failures.extend(check_change_impact_affirmed(conn, work_order_id, db_path))

        # WO-ESCALATION-LADDER T3: an escalated WO (reopened because the deterministic
        # verifier said NOT FIXED) must re-close through a PASSING independent review.
        # For escalated WOs the independent_review gate is mandatory: the gaps/unreviewable
        # bypasses below do NOT apply, and force cannot silently skip it (handled at the
        # force check). Non-escalated WOs keep their existing bypass semantics.
        from core.work_orders.escalation import read_escalation as _read_escalation

        _esc_row = _read_escalation(work_order_id, db_path=db_path)
        _is_escalated = bool(_esc_row and (_esc_row.get("escalation_level") or 0) >= 1)

        # T3: Gaps found via inline verify — bypass only the independent_review gate
        # failure. The original WO closes with gaps registered; the gap WO remediates.
        # Skipped for escalated WOs: a gappy (failed) review is not the required pass.
        if _has_gaps and not _is_escalated:
            gate_failures = [f for f in gate_failures if not f.startswith("independent_review")]

        # WO-REVIEW-TRACEABILITY: Unreviewable + passing AC gate → close proceeds.
        # The AC gate is the authoritative close blocker. When the grader is unreviewable
        # (no commit evidence) but all executable checks pass, the independent_review
        # gate failure is advisory only — bypass it so close is not hard-blocked.
        # Unreviewable + failing/missing AC → the AC gate failure still blocks close.
        # Skipped for escalated WOs: re-close demands a genuine passing review, not an
        # unreviewable verdict (WO-ESCALATION-LADDER T3).
        _is_unreviewable = (
            _verify_ran and _verify_result is not None and _verify_result.get("unreviewable")
        )
        if _is_unreviewable and not ac_failures and not _is_escalated:
            gate_failures = [f for f in gate_failures if not f.startswith("independent_review")]

        # THE SAME RULE FOR A VERDICT THAT WAS STORED BY AN EARLIER CALL. `_verify_ran` is
        # True only in the call that ran verify, so a second close (after affirm-impact, a
        # blocked first attempt, ...) found a fresh stored unreviewable verdict, did not
        # re-run verify, skipped the waiver above and refused the verdict the first close
        # had waived (work order e8d5a9f6). Keyed on the gate's own unreviewable refusal,
        # so a stale / failed / incomplete verdict is still refused.
        _stored_unreviewable: list[str] = []
        if not _is_unreviewable:
            gate_failures, _stored_unreviewable = waive_stored_unreviewable_verdict(
                gate_failures, ac_failures=ac_failures, escalated=_is_escalated
            )
        if _stored_unreviewable:
            _bookkeeping_errors["verify_warning"] = stored_unreviewable_warning(
                _stored_unreviewable
            )

        # T3: mandatory review for escalated WOs — independent_review failures block
        # the close even under force. force may still bypass OTHER gates, but it can
        # never silently re-close an escalated WO whose adversarial review did not pass.
        if _is_escalated:
            _ir_failures = [f for f in gate_failures if f.startswith("independent_review")]
            if _ir_failures:
                return {
                    **_bookkeeping_errors,
                    "ok": False,
                    "error": (
                        "Escalated work order requires a passing independent review before "
                        "re-close — this gate cannot be bypassed with force."
                    ),
                    "failures": _ir_failures,
                    "escalated": True,
                }

        if gate_failures and not force:
            return {
                **_bookkeeping_errors,
                "ok": False,
                "error": "Gate check failed",
                "failures": gate_failures,
            }

        # A FORCED CLOSE NEEDS THE OWNER, NAMING WHAT IT SKIPS. `executable_ac` is always
        # among them: a forced close does not evaluate the acceptance criteria at all.
        # The answer is consumed here, once, BEFORE the close mutates anything.
        _owner_used: str | None = None
        _owner_via: str | None = None
        if force and require_owner_answer:
            from .owner_challenge import consume, normalise_gates

            _to_skip = sorted({*normalise_gates(gate_failures), "executable_ac"})
            _consumed = consume(
                owner_answer,
                work_order_id=work_order_id,
                act="force",
                db_path=db_path,
                gates=_to_skip,
            )
            if not _consumed["ok"]:
                return {
                    **_bookkeeping_errors,
                    "ok": False,
                    "error": f"--force needs an owner answer: {_consumed['error']}",
                    "gates_to_skip": _to_skip,
                    "next_command": (
                        f"ds work-order challenge {work_order_id} --force --gates"
                        f" {','.join(_to_skip)}"
                    ),
                }
            _owner_used = _consumed["answer"]
            _owner_via = _consumed.get("answered_via")

        # MAIN MUST BE GREEN. Read live -- never from the cache -- because this is the
        # moment the claim "this is done" is made, and it is the one the cache exists to
        # be too fast for.
        #
        # This used to be read AFTER the row was written and attached to the result as an
        # advisory. Three times in one day a work order's own merge put main red and the
        # work was closed anyway, because the only thing standing between the two was an
        # operator noticing a line of output.
        #
        # UNKNOWN DOES NOT REFUSE. An absent `gh`, a rate limit, or a run nobody has
        # started yet all read unknown; refusing there would make closing depend on
        # network weather, and a check nobody can satisfy is bypassed by habit until it
        # means nothing. Only a KNOWN red main refuses.
        # THE WORK ORDER'S OWN REPOSITORY, not wherever Dream Studio lives. A project
        # with no recorded checkout yields None, and the read then reports unknown --
        # which does not block, so a project DS only tracks is never gated on a branch it
        # does not own.
        from .delivery_boundary import read_delivery_boundary
        from .verify_executor import resolve_project_root

        _bound = (read_delivery_boundary(work_order_id, db_path=db_path) or {}).get(
            "checkout_bound"
        )
        _ci_root = (
            resolve_project_root(work_order_id, db_path)
            if _bound
            else project_repo_root(meta.get("project_id"), db_path=db_path)
        )
        _ci_block = main_ci_blocks_close(_ci_root, force=force) if _ci_root else None
        if _ci_block is not None:
            return {
                **_bookkeeping_errors,
                "ok": False,
                "error": (
                    "main is RED, so this work order is not done: the work is on the"
                    " default branch and the default branch is failing. Fix main, or"
                    " close with --force if this red is not yours (the bypass is"
                    " recorded)."
                ),
                "main_ci": _ci_block,
                "failures": ["main_ci_green"],
            }

        now = datetime.now(UTC).isoformat()

        # A CI repair may extend the pinned end while close evaluates gates. Hold
        # the writer lock for this final comparison and status write, so a close
        # cannot certify the old review after the boundary has changed.
        if _close_boundary.get("checkout_bound"):
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            current_boundary = read_delivery_boundary(work_order_id, db_path=db_path, conn=conn)
            bound_fields = ("repo_root", "start_commit", "end_commit", "checkout_bound")
            if current_boundary is None or any(
                current_boundary.get(field) != _close_boundary.get(field) for field in bound_fields
            ):
                return {
                    "ok": False,
                    "error": "bound checkout changed while close evaluated its review and gates",
                    "work_order_id": work_order_id,
                }

        # THE PHASE IS HELD, NOT JUST CHECKED. The top of this function refuses a phase
        # close does not come from, but everything between there and here -- verify can run
        # for ten minutes -- happened on the strength of that one read, and this write was
        # unconditional: a `ds work-order block` landing in the window was silently
        # overwritten with `closed` (receiver's-view lane, 2026-09-23). The write now
        # carries the condition itself, so SQLite checks and writes as one statement, and
        # nothing is announced unless it landed.
        _closeable = CLOSEABLE_WORK_ORDER_STATUSES
        _landed = conn.execute(
            "UPDATE business_work_orders"
            " SET status = ?, closed_at = ?, updated_at = ?, last_updated_at = ?"
            f" WHERE work_order_id = ? AND status IN ({sql_placeholders(_closeable)})",
            (
                status_for("work_order.closed", work_order=True),
                now,
                now,
                now,
                work_order_id,
                *_closeable,
            ),
        ).rowcount
        if not _landed:
            _now_status = conn.execute(
                "SELECT status FROM business_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            _now_status = _now_status[0] if _now_status else None
            return {
                **_bookkeeping_errors,
                "ok": False,
                "error": transition_refusal(work_order_id, _now_status, "closed")
                or f"Work order {work_order_id} changed phase while closing ({_now_status}).",
                "status": _now_status,
                "phase_refused": True,
            }

        if force and gate_failures:
            for reason in gate_failures:
                try:
                    import spool.writer as _spool_writer

                    from canonical.events.envelope import CanonicalEventEnvelope

                    envelope = CanonicalEventEnvelope(
                        event_type="gate.bypassed",
                        session_id=None,
                        payload={
                            "work_order_id": work_order_id,
                            "gate": reason.split(":")[0],
                            "reason": reason,
                            **({"owner_answer": _owner_used} if _owner_used else {}),
                            **({"owner_answer_via": _owner_via} if _owner_via else {}),
                        },
                        timestamp=now,
                        severity="warning",
                        trace={
                            "domain": "sdlc",
                            "work_order_id": work_order_id,
                            "milestone_id": wo_milestone_id,
                            "project_id": project_id,
                            "attribution_status": "fully_attributed",
                            **({"mcp_client": actor} if actor else {}),
                        },
                    )
                    _spool_writer.write_event(envelope.to_dict())
                except Exception:
                    pass

        try:
            import spool.writer as _spool_writer

            from canonical.events.envelope import CanonicalEventEnvelope

            envelope = CanonicalEventEnvelope(
                event_type="work_order.closed",
                session_id=None,
                payload={
                    "work_order_id": work_order_id,
                    "title": title,
                    "project_id": project_id,
                    "forced": force,
                },
                timestamp=now,
                severity="info",
                trace={
                    "domain": "sdlc",
                    "work_order_id": work_order_id,
                    "milestone_id": wo_milestone_id,
                    "project_id": project_id,
                    "attribution_status": "fully_attributed",
                    **author_trace(actor),
                },
            )
            _spool_writer.write_event(envelope.to_dict())
        except Exception:
            pass

        next_wo: dict[str, Any] | None = None
        milestone_complete = False
        if wo_milestone_id:
            next_row = conn.execute(
                "SELECT work_order_id, title, work_order_type, sequence_order"
                " FROM business_work_orders"
                " WHERE milestone_id = ? AND work_order_id != ? AND status = 'created'"
                " ORDER BY sequence_order ASC NULLS LAST, created_at ASC LIMIT 1",
                (wo_milestone_id, work_order_id),
            ).fetchone()
            if next_row:
                next_wo = {
                    "work_order_id": next_row[0],
                    "title": next_row[1],
                    "type": next_row[2],
                    "sequence_order": next_row[3],
                    "next_command": f"ds work-order start {next_row[0]}",
                }
            else:
                remaining = conn.execute(
                    "SELECT COUNT(*) FROM business_work_orders"
                    " WHERE milestone_id = ? AND work_order_id != ?"
                    f" AND status NOT IN ({terminal_wo_status_placeholders()})",
                    (wo_milestone_id, work_order_id, *TERMINAL_WO_STATUSES),
                ).fetchone()[0]
                if remaining == 0:
                    milestone_complete = True

    result: dict[str, Any] = {
        "ok": True,
        "work_order_id": work_order_id,
        "title": title,
        "status": "closed",
        "forced": force,
        "bypassed_gates": gate_failures if force else [],
    }
    if _owner_used:
        result["owner_answer"] = _owner_used
        result["owner_answer_via"] = _owner_via
    # NOT EVALUATED REACHES THE OPERATOR, or it was not recorded at all. `1a212a8`
    # stopped a forced close paying for the acceptance-criteria run it overrides and
    # wrote "recorded as NOT EVALUATED, never as a pass" -- but the marker went into a
    # local stats dict that only fed a boolean, so the close itself said nothing. A
    # forced close with no AC failures then reads exactly like a forced close whose
    # criteria all passed, which is the collapse that commit named and did not prevent.
    if _ac_stats.get("skipped"):
        result["acceptance_criteria"] = _ac_stats["skipped"]
    if _symptom_checks:
        result["symptom_checks"] = _symptom_checks
    # Bookkeeping that did not land is stated, not swallowed. An unrecorded boundary or
    # ownership set does not block the close -- it makes a later verify grade a wider
    # range than it should, which is a thing the operator can only act on if told.
    result.update(_bookkeeping_errors)
    result.update(criteria_result_fields(_criteria_report))

    # WO-SEPARATE-TEST-RUNNER gap (e3a17189): a close whose review certified by
    # READING must not read the same as one a test run backs. all_tests_pass
    # executes the WO's own checks, but an attested WO or one with no TEST-CHECK
    # registered can still reach here — and "closed" then implies execution that
    # never happened. Advisory: it states the basis, it does not block.
    try:
        from core.gates.merge_readiness import work_order_execution_caveat

        # checks_ran_here is EARNED, and it is measured at the place that actually
        # runs them: the ALWAYS-ON AC gate above, which executes every TEST-CHECK on
        # every close regardless of WO type. Two wrong versions preceded this one —
        # asserting True unconditionally (a forced close bypasses execution and would
        # have gone silent about it), then deriving it from the type's
        # `all_tests_pass` gate, which most WO types do not list. The second printed
        # a FALSE caveat on this feature's own clean close: "none ran during verify",
        # moments after the AC gate had run all three. Counting what ran cannot be
        # wrong in either direction.
        _tests_gate_ran = int(_ac_stats.get("test_checks_executed") or 0) > 0
        _exec_caveat = work_order_execution_caveat(
            work_order_id,
            db_path=db_path,
            planning_root=p_root,
            checks_ran_here=_tests_gate_ran,
        )
        if _exec_caveat:
            result["test_execution_warning"] = _exec_caveat

        # WO-GAP-FANOUT: the attach-loop bound, surfaced where work is declared done.
        from core.gates.merge_readiness import work_order_attachment_pressure

        _pressure = work_order_attachment_pressure(
            work_order_id, db_path=db_path, planning_root=p_root
        )
        if _pressure:
            result["attachment_pressure"] = _pressure
    except Exception:
        pass  # an advisory must never affect a close

    # WO-MAINRED-VISIBILITY: a WO must not be declared done while its own merge
    # has main red without the operator seeing it. Advisory only — never blocks,
    # never alters a gate outcome; an unknown status stays silent rather than
    # crying wolf.
    try:
        from core.health.main_ci import main_ci_status, main_ci_warning

        # WO-MAINCI-CACHE: close reads LIVE (max_age_seconds=0). doctor and
        # project state accept a short-TTL cached answer because they run
        # constantly; declaring work done is the one low-frequency,
        # high-consequence moment that must not be told about main by a cache.
        _main_ci = main_ci_status(repo_root=source_root, max_age_seconds=0)
        _warning = main_ci_warning(_main_ci)
        if _warning:
            result["main_ci_warning"] = _warning
            result["main_ci"] = _main_ci
    except Exception:
        pass  # status reporting must never affect a close

    # WO-FALSIFY-FIRST-PASS: surface the WO's open UNVERIFIED risk ledger at
    # close. A residual risk the falsification analyst could not test must be
    # visible when the WO is declared done — otherwise "closed" reads as "no
    # known risk", which is exactly the silence this milestone removes.
    result.update(unverified_risk_fields(work_order_id, planning_root=p_root, db_path=db_path))
    if _verify_ran and _verify_result is not None and _verify_result.get("unreviewable"):
        result["verify_warning"] = _verify_result.get("summary") or (
            "independent review unreviewable: no commit evidence found."
        )
        _unreviewable_graders = _verify_result.get("unreviewable_graders")
        if _unreviewable_graders:
            result["unreviewable_graders"] = _unreviewable_graders
    if next_wo:
        result["next_work_order"] = next_wo
        result["next_command"] = next_wo["next_command"]
        seq = next_wo.get("sequence_order")
        seq_str = f" (seq={seq})" if seq is not None else ""
        next_id = next_wo["work_order_id"]
        next_title = next_wo["title"]
        result["next_block"] = (
            f"NEXT WORK ORDER: {next_title}{seq_str}"
            f" / ID: {next_id}"
            f" / Run: ds work-order start {next_id}"
        )
    elif milestone_complete and wo_milestone_id:
        result["milestone_complete"] = True
        result["milestone_id"] = wo_milestone_id
        result["next_command"] = f"ds milestone close {wo_milestone_id}"
        result["next_block"] = f"MILESTONE COMPLETE / Run: ds milestone close {wo_milestone_id}"
    else:
        result["next_block"] = "NO NEXT WORK ORDER FOUND"

    # Report-only continuation (WO-CLOSE-REPORT-ONLY): advertise the next ready WO
    # (or the registered remediation WOs) via _apply_report_only_continuation — see
    # close_continuation.py for the full rationale (extracted verbatim; called here
    # where the inline block used to sit). Close deliberately does NOT auto-start
    # anything.
    _apply_report_only_continuation(
        result,
        verify_ran=_verify_ran,
        verify_result=_verify_result,
        project_id_for_autostart=_project_id_for_autostart,
        has_gaps=_has_gaps,
        title=title,
        work_order_id=work_order_id,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )

    # Flush the work_order.closed spool event through the projection pipeline so
    # callers see status='closed' in the read model without a manual sync_tick.
    # Best-effort — a transient projection failure degrades to the daemon's next cycle.
    try:
        from core.projections.runner import sync_tick as _sync_tick_post

        _sync_tick_post()
    except Exception:
        pass

    return result
