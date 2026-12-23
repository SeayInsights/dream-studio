"""Work-order start composer.

WO-GF-WO-LIFECYCLE: split from ``core/work_orders/start.py``. Holds
``start_work_order`` — reads (or accepts pre-read) brief data, enforces the
no-brief-for-UI and milestone-ordering guards, stores context, updates the
row to in_progress, emits the ``work_order.started`` spool event, and returns
a result dict. No logic changes — extracted verbatim from the original
module.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.event_store.studio_db import _connect

from .start_shared import _check_sequence_order
from core.work_orders.task_status import status_for, transition_refusal


def _resolve_wo_repo_root(work_order_id: str, db_path: Path, source_root: Path) -> Path:
    """The repo the WO's work happens in — its project's ``project_path``.

    Falls back to ``source_root`` when the project has no recorded path. The
    boundary must be stamped against the TARGET repo, not against whatever
    directory DS happens to be running from: a cross-project WO's commits live in
    the other repo, and stamping DS's HEAD would record a boundary that ranges
    over the wrong history entirely.
    """
    try:
        from core.work_orders.verify_executor import resolve_project_root

        resolved = resolve_project_root(work_order_id, db_path)
        if resolved is not None:
            return Path(resolved)
    except Exception:
        pass
    return source_root


def start_work_order(
    *,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
    planning_root: Path | None = None,
    accept_no_brief: bool = False,
    brief_data: dict[str, Any] | None = None,
    in_sequence: bool = False,
    accept_structure: str | None = None,
    actor: str | None = None,
    checkout_root: Path | None = None,
) -> dict[str, Any]:
    """Compose read/write/mutate to start a work order.

    Skills should call this directly. If a missing design brief is acceptable
    (the skill has already confirmed with the user), pass `accept_no_brief=True`.

    Pass `in_sequence=True` to abort (exit 1 equivalent: ok=False) when
    earlier-sequence WOs in the same milestone are not yet closed.

    Returns:
        `{"ok": True, "work_order_id": ..., "title": ..., "type": ...,
          "project_id": ..., "context_path": ..., "workflow": {...},
          "next_step": ...}`

    Or on guard failure:
        `{"ok": False, "error": ..., "requires_brief_confirmation": True}` —
        caller must re-call with `accept_no_brief=True` to proceed.

    ``actor``, when given, is an MCP client's name -- see
    ``core.work_orders.mutations.start_task``'s docstring for why it is not
    ``session_id`` and lands in the emitted event's ``trace.mcp_client`` instead.
    """

    if brief_data is None:
        # Lazy import (not module-level): keeps `read_work_order_brief` a
        # bare-name call resolved against start_brief's live globals on every
        # invocation, so `patch("core.work_orders.start_brief.read_work_order_brief",
        # ...)` in tests intercepts it — a static top-level import would freeze
        # the reference at start_main import time and silently bypass the patch.
        from .start_brief import read_work_order_brief

        brief_data = read_work_order_brief(
            work_order_id=work_order_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if not brief_data.get("ok"):
        return brief_data

    # THE PHASES RUN IN ORDER, and start is the move from `created`. It checked no status
    # at all, so a work order at `pushed` or `closed` could be started again, silently
    # erasing the phases after it. Starting one already `in_progress` is a resume -- the
    # status does not move -- and stays allowed, because a new session picks work up that
    # way.
    _current = brief_data.get("status")
    if _current != "in_progress":
        _refusal = transition_refusal(work_order_id, _current, "in_progress")
        if _refusal:
            return {"ok": False, "error": _refusal, "status": _current}

        from .feature_review_process import brief_refusal
        from .start_shared import _require_db as _brief_db

        _missing_feature_brief = brief_refusal(
            work_order_id,
            brief_data.get("description"),
            db_path=_brief_db(source_root, dream_studio_home),
        )
        if _missing_feature_brief:
            return {"ok": False, "error": _missing_feature_brief, "work_order_id": work_order_id}

    if brief_data.get("brief_warning") and not accept_no_brief:
        return {
            "ok": False,
            "requires_brief_confirmation": True,
            "error": (
                "No locked design brief found for this UI work order. "
                "Run `website:discover` first, or re-invoke with accept_no_brief=True "
                "(or `--accept-no-brief` on the CLI) to proceed without one."
            ),
            "work_order_id": work_order_id,
        }

    # WO-WO-LIFECYCLE-SURFACE: A DECLARED DEPENDENCY BLOCKS; MILESTONE ORDER INFORMS.
    #
    # This gate used to refuse whenever ANY work order in ANY earlier milestone was
    # incomplete. It refused to let the work order that removes the constraint be
    # started — "17 work order(s) in earlier milestones are incomplete" — which is the
    # clearest possible demonstration of the problem. Operator: walking down a straight
    # line does not always make sense.
    #
    # A dependency edge is a real statement that this work cannot proceed yet, and the
    # ready-set query already honours 88 of them. An earlier milestone merely having open
    # work is not: 45 open milestones exist and most are independent. So dependencies
    # refuse, and out-of-order milestone work is REPORTED and allowed.
    blocking_deps = brief_data.get("blocking_dependency_count", 0)
    if blocking_deps > 0:
        return {
            "ok": False,
            "error": (
                f"Cannot start this work order — {blocking_deps} declared dependenc(y/ies) "
                f"are not closed yet. See 'ds work-order list' for their status, or "
                f"'ds work-order remove-dep' if the dependency no longer holds."
            ),
        }
    _out_of_order = brief_data.get("blocking_milestone_count", 0)

    # Sequence-order check: warn (or abort if in_sequence) when lower-seq WOs
    # in the same milestone are not yet closed.
    # Lazy import (not module-level) — see the `read_work_order_brief` note above;
    # keeps `patch("core.work_orders.start_shared._require_db", ...)` able to
    # intercept every call site below.
    from .start_shared import _require_db

    _db_path_for_seq = _require_db(source_root, dream_studio_home)
    from .delivery_boundary import read_delivery_boundary

    existing_boundary = (
        read_delivery_boundary(work_order_id, db_path=_db_path_for_seq)
        if _current == "in_progress"
        else None
    )
    if (
        _current == "in_progress"
        and checkout_root is not None
        and (existing_boundary is None or not existing_boundary.get("checkout_bound"))
    ):
        return {
            "ok": False,
            "error": "an in-progress work order needs bind-checkout with an explicit base commit",
        }
    if checkout_root is not None:
        from .project_roots import resolve_project_roots, validate_checkout

        declared = resolve_project_roots(work_order_id, _db_path_for_seq).declared
        if declared is None:
            return {"ok": False, "error": "work order has no registered project path"}
        try:
            checkout_root = validate_checkout(declared, checkout_root)
        except (ValueError, RuntimeError) as exc:
            return {"ok": False, "error": str(exc)}
        if (
            existing_boundary
            and Path(existing_boundary.get("repo_root") or "").resolve() != checkout_root
        ):
            return {
                "ok": False,
                "error": "work order already has a different checkout; use bind-checkout to correct it",
            }
    _seq_blockers = _check_sequence_order(work_order_id, _db_path_for_seq)
    if _seq_blockers:
        blocker_lines = "; ".join(
            f"{b['title']} (seq={b['sequence_order']}, id={b['work_order_id']})"
            for b in _seq_blockers
        )
        if in_sequence:
            return {
                "ok": False,
                "error": (
                    f"Out-of-sequence start blocked — {len(_seq_blockers)} earlier WO(s)"
                    f" in this milestone are not closed: {blocker_lines}"
                ),
                "sequence_blockers": _seq_blockers,
            }
        # Soft warning — callers receive the list and can surface it.
        # Execution continues: Proceeding.

    # WO-WO-LIFECYCLE-SURFACE: THE TWO STRUCTURAL INVARIANTS — REPORTED HERE, REFUSED AT
    # CLOSE.
    #
    # Start looks like the right place to refuse and is not. The scoping flow decomposes
    # only the first work order of the active milestone; the authoring path says
    # the rest "get tasks when they are started (by calling start_work_order())". So a work
    # order legitimately arrives at start with zero tasks and acquires them immediately
    # after — refusing here would block the documented authoring path, and it did: it broke
    # 18 existing tests whose fixtures seed a work order and no tasks, which is exactly the
    # shape start is supposed to accept.
    #
    # Close is where the claim is made. "This work order is done" with one task is a claim
    # about a unit that was mis-sized, and by then the count is a fact rather than a
    # not-yet. So start SAYS SO and proceeds; close refuses, with a recorded reason as the
    # only way through.
    #
    # Measured 2026-08-28: of 128 open work orders, 49 carry one task or none and 4 sit in
    # a milestone with no sibling — 52 distinct work orders the close gate would refuse.
    from .structural_invariants import check_structure
    from .structural_invariants import render as _render_structure

    _structure = check_structure(work_order_id, db_path=_db_path_for_seq)
    if accept_structure:
        from .structural_invariants import record_exception

        try:
            record_exception(work_order_id, accept_structure, db_path=_db_path_for_seq)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "work_order_id": work_order_id}

    # Preflight gate removed migration 148 (WO-SCHEMALEAN): the
    # business_work_order_preflights stack was unwired (no writer, permanent no-op)
    # and duplicative of the live CI blast-radius gate.

    p_root = planning_root or Path.cwd() / ".planning"
    now = datetime.now(UTC).isoformat()
    # Lazy import (not module-level) — see the `read_work_order_brief` note above;
    # keeps `patch("core.work_orders.start_context.write_work_order_context", ...)`
    # able to intercept this call.
    from .start_context import write_work_order_context

    context_path = write_work_order_context(
        brief_data, planning_root=p_root, now=now, db_path=_db_path_for_seq
    )

    # WO-VERIFY-GRADES-DELIVERY: stamp the change-set boundary NOW, while it is a
    # fact rather than something to reconstruct later. Verify has been locating a
    # WO's work by grepping history for its uuid or title — which fails for a
    # squash merge, a reworded title, unpushed work, a commit that names the WO by
    # its human tag, or a non-git target, none of which mean nothing was
    # delivered. Recording start_commit here makes the range start_commit..HEAD,
    # with no message convention involved.
    #
    # Deliberately best-effort: refusing to start work because a boundary could
    # not be written would be a worse defect than the one it fixes.
    from .delivery_boundary import record_delivery_boundary

    _boundary = (
        {**existing_boundary, "recorded": True}
        if existing_boundary
        else record_delivery_boundary(
            work_order_id,
            repo_root=checkout_root
            or _resolve_wo_repo_root(work_order_id, _db_path_for_seq, source_root),
            db_path=_db_path_for_seq,
            now=now,
            checkout_bound=checkout_root is not None,
        )
    )
    if (
        checkout_root is not None or "already exists" in (_boundary.get("record_error") or "")
    ) and not _boundary.get("recorded"):
        return {
            "ok": False,
            "error": "checkout binding could not be recorded; work order was not started",
            "detail": _boundary.get("record_error"),
        }

    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        envelope = CanonicalEventEnvelope(
            event_type="work_order.started",
            session_id=None,
            payload={
                "work_order_id": work_order_id,
                "title": brief_data["title"],
                "type": brief_data["type_id"],
                "project_id": brief_data["project_id"],
            },
            timestamp=now,
            severity="info",
            trace={
                "domain": "sdlc",
                "work_order_id": work_order_id,
                "milestone_id": brief_data.get("milestone_id"),
                "project_id": brief_data["project_id"],
                "attribution_status": "fully_attributed",
                **({"mcp_client": actor} if actor else {}),
            },
        )
        _spool_writer.write_event(envelope.to_dict())
    except Exception:
        pass

    try:
        _db = _require_db(source_root, dream_studio_home)
        with _connect(_db) as conn:
            conn.execute(
                "UPDATE business_work_orders"
                " SET status = ?, started_at = ?, updated_at = ?, last_updated_at = ?"
                " WHERE work_order_id = ?",
                (status_for("work_order.started", work_order=True), now, now, now, work_order_id),
            )
    except Exception:
        pass

    result: dict[str, Any] = {
        "ok": True,
        "work_order_id": work_order_id,
        "title": brief_data["title"],
        "type": brief_data["type_id"],
        "project_id": brief_data["project_id"],
        # WO-FILESDB-C2: context lives in the authority (kind='context'); context_path
        # is None when stored in the DB (read it via `ds work-order artifact <id> context`),
        # and a .planning path only on the unreleased-migration disk fallback.
        "context_path": str(context_path) if context_path else None,
        "context_in_authority": context_path is None,
    }
    # Out-of-milestone-order work is now allowed and REPORTED. Removing the signal
    # entirely would lose something useful ("you are ahead of the sequence"); keeping it
    # as a refusal kept a project of independent milestones single-file.
    # The structural invariants, said at the moment they are cheapest to satisfy. Not a
    # refusal here — see the note above the check — but not silence either: a work order
    # that reaches close still carrying one task will be refused there, and the author
    # should hear it while adding a task is still the natural next thing to do.
    if _structure:
        result["structure_warning"] = _render_structure(_structure, work_order_id, refusing=False)
        result["structure_violations"] = [
            {"scope": v.scope, "found": v.found, "required": v.required} for v in _structure
        ]

    if _out_of_order:
        result["out_of_milestone_order"] = (
            f"{_out_of_order} work order(s) in earlier milestones are still open. That is"
            " allowed — milestone order is a hint, declared dependencies are the"
            " constraint — but if this work truly depends on any of them, record it with"
            " 'ds work-order add-dep' so the gate can enforce it."
        )

    # WO-ESCALATION-LADDER T5: the manual path honors the escalation capability flag.
    # An escalated WO routes its (re)try to a more capable model; surface the resolved
    # executor so the operator/agent runs it there. The autonomous loop honors the same
    # flag via `ds work-order executor` (resolve_executor is the single source of truth).
    try:
        from core.work_orders.escalation import read_escalation, resolve_executor

        _esc_db = _require_db(source_root, dream_studio_home)
        result["executor"] = resolve_executor(work_order_id, db_path=_esc_db)
        _esc_row = read_escalation(work_order_id, db_path=_esc_db)
        if _esc_row and (_esc_row.get("escalation_level") or 0) >= 1:
            result["escalation"] = {
                "level": _esc_row["escalation_level"],
                "designated_executor": _esc_row.get("designated_executor"),
                "retry_count": _esc_row.get("retry_count"),
            }
    except Exception:
        pass

    workflow_template = brief_data.get("workflow_template")
    if workflow_template:
        result["workflow"] = {
            "template": workflow_template,
            "first_node": "think",
            "invoke": f"workflow: {workflow_template}",
        }
        result["next_step"] = (
            f"This work order uses the `{workflow_template}` workflow. "
            f"First node: `think`. Invoke `ds-core:think` to begin."
        )

    # Attach soft sequence warning when lower-seq WOs were detected.
    if _seq_blockers:
        blocker_lines = "; ".join(
            f"{b['title']} (seq={b['sequence_order']}, id={b['work_order_id']})"
            for b in _seq_blockers
        )
        result["sequence_warning"] = (
            f"WARNING: {len(_seq_blockers)} earlier WO(s) in this milestone are not closed:"
            f" {blocker_lines}. Proceeding."
        )
        result["sequence_blockers"] = _seq_blockers

    # pending_audits feature retired (migration 131): writer defer_project_audit()
    # was dead, table dropped. The advisory reader is removed with it.

    # WO-VERIFY-GRADES-DELIVERY: report the stamped boundary. A boundary recorded
    # where nobody can see it is the engine-key-with-no-reader shape this milestone
    # keeps finding — and it matters most in the case where it did NOT get
    # recorded, because verify will silently fall back to the old uuid grep and the
    # operator has no way to know why. Additive keys only.
    result["delivery_boundary"] = {
        "start_commit": _boundary.get("start_commit"),
        "recorded": _boundary.get("recorded"),
        "repo_root": _boundary.get("repo_root"),
        "checkout_bound": _boundary.get("checkout_bound", False),
    }
    if _boundary.get("start_commit_reason") or _boundary.get("record_error"):
        result["delivery_boundary_note"] = (
            "no start commit was stamped for this work order"
            f" ({_boundary.get('start_commit_reason') or _boundary.get('record_error')})."
            " Verify will fall back to locating the change set by commit-message"
            " search, which fails for squash merges, reworded titles and unpushed work."
        )

    return result
