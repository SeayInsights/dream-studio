"""Work-order lifecycle mutations: task-done, block, unblock."""

from __future__ import annotations

import os
import re
import sqlite3
import uuid
from contextlib import nullcontext
from datetime import datetime, UTC
from pathlib import Path
from typing import Any
from core.event_store.studio_db import _connect
from core.work_orders.models import (
    DEFAULT_WORK_ORDER_PRIORITY,
    WORK_ORDER_PRIORITIES,
)
from core.work_orders.type_registry import work_order_type_names
from core.work_orders.task_status import (
    BLOCKABLE_WORK_ORDER_STATUSES,
    TASK_ABANDONED_STATUSES,
    TASK_DONE_STATUSES,
    is_open,
    remembers_block_phase,
    sql_placeholders,
    status_for,
    transition_refusal,
)


def _write_or_defer_board_event(
    writer: Any, event: dict[str, Any], deferred_events: list[dict[str, Any]] | None
) -> None:
    if deferred_events is not None:
        deferred_events.append(event)
    else:
        writer.write_event(event)


def _require_db(source_root: Path, dream_studio_home: Path | None) -> Path:
    # Lazy import via ds.py — see core.projects.queries._require_db for rationale.
    from interfaces.cli.ds import resolve_installed_runtime_paths

    paths = resolve_installed_runtime_paths(
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    if not paths.sqlite_path.exists():
        from core.config.sqlite_bootstrap import missing_authority_message

        raise RuntimeError(
            missing_authority_message(
                paths.sqlite_path,
                "Dream Studio SQLite authority is missing. Run rehearsal-install first.",
            )
        )
    return paths.sqlite_path


def start_task(
    *,
    work_order_id: str,
    task_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """Move a task from ``created`` to ``in_progress``.

    WHY THE MIDDLE STATE HAD TO EXIST. Tasks went ``created -> complete`` with nothing
    between, so at any instant there was no current task -- and "what is being worked on
    right now" had no answer in the authority. That is also why token spend could be
    attributed to a work order and no further: a turn cannot be charged to a task when no
    task claims to be running.

    IT IS A CLAIM, NOT A LOCK. Several tasks may be in progress at once; the model
    routinely advances more than one in a turn, and refusing the second start would push
    callers into not recording the first. What the caller gets back is
    ``siblings_in_progress`` so an ambiguous attribution is visible rather than guessed at
    downstream.

    Starting an already-started task is not an error -- it returns ``already: True`` and
    changes nothing. A mutation that raised there would make a retry after a lost response
    worse than the lost response.

    ``actor``, when given, is an MCP client's name (see integrations.mcp.tools) -- NOT a
    session_id. session_id correlates an event to a real row in raw_sessions (token
    capture, friction-signal harvesting, handoff tracking); an MCP client name is not
    that and must never be written there. It lands in the emitted event's
    ``trace.mcp_client`` instead, a free-form key nothing else reads yet. A terminal/CLI
    caller passes nothing, and the key is simply absent -- matching this repo's existing
    "operator at a terminal" trust model rather than inventing a synthetic actor for it.
    """
    db_path = _require_db(source_root, dream_studio_home)
    now = datetime.now(UTC).isoformat()

    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT t.task_id, t.work_order_id, t.title, t.status, t.project_id,"
            " wo.milestone_id"
            " FROM business_tasks t"
            " LEFT JOIN business_work_orders wo ON t.work_order_id = wo.work_order_id"
            " WHERE t.task_id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": f"Task not found: {task_id}"}

        _tid, t_wo, t_title, t_status, t_project_id, t_milestone_id = row
        if t_wo != work_order_id:
            return {
                "ok": False,
                "error": (f"Task {task_id} belongs to work order {t_wo}, not {work_order_id}."),
            }
        if t_status == "complete":
            return {"ok": False, "error": f"Task {task_id} is already complete."}
        if t_status == "in_progress":
            return {"ok": True, "already": True, "task_id": task_id, "title": t_title}

        conn.execute(
            "UPDATE business_tasks SET status = ?, updated_at = ? WHERE task_id = ?",
            (status_for("task.started"), now, task_id),
        )
        siblings = conn.execute(
            "SELECT COUNT(*) FROM business_tasks"
            " WHERE work_order_id = ? AND status = 'in_progress' AND task_id != ?",
            (work_order_id, task_id),
        ).fetchone()[0]
        conn.commit()

    event_write_error: str | None = None
    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope
        from canonical.events.types import EventType

        _envelope = CanonicalEventEnvelope(
            event_type=EventType.TASK_STARTED.value,
            session_id=None,
            payload={"task_id": task_id, "work_order_id": work_order_id},
            timestamp=now,
            severity="info",
            trace={
                "domain": "sdlc",
                "project_id": t_project_id,
                "milestone_id": t_milestone_id,
                "work_order_id": work_order_id,
                "task_id": task_id,
                "attribution_status": "fully_attributed",
                **({"mcp_client": actor} if actor else {}),
            },
        ).to_dict()
        _spool_writer.write_event(_envelope)
    except Exception as _exc:
        event_write_error = f"{type(_exc).__name__}: {_exc}"[:200]

    return {
        "ok": True,
        "task_id": task_id,
        "title": t_title,
        "status": "in_progress",
        "work_order_id": work_order_id,
        # VISIBLE, NOT GUESSED. More than one task in progress is a real state, and a
        # reader attributing spend needs to know the answer is ambiguous rather than
        # receive a confident wrong one.
        "siblings_in_progress": siblings,
        **({"event_write_error": event_write_error} if event_write_error else {}),
    }


def mark_task_done(
    *,
    work_order_id: str,
    task_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
    planning_root: Path | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """``actor``, when given, is an MCP client's name -- see ``start_task``'s docstring
    for why this is not ``session_id``. Lands in the emitted event's
    ``trace.mcp_client``; absent for a terminal/CLI caller."""
    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        task_row = conn.execute(
            "SELECT t.task_id, t.work_order_id, t.title, t.status, t.project_id,"
            " wo.milestone_id"
            " FROM business_tasks t"
            " LEFT JOIN business_work_orders wo ON t.work_order_id = wo.work_order_id"
            " WHERE t.task_id = ?",
            (task_id,),
        ).fetchone()
        if task_row is None:
            return {"ok": False, "error": f"Task not found: {task_id}"}

        t_id, t_wo_id, t_title, t_status, t_project_id, t_milestone_id = task_row
        if t_wo_id != work_order_id:
            return {
                "ok": False,
                "error": f"Task {task_id} does not belong to work order {work_order_id}",
            }

        now = datetime.now(UTC).isoformat()

        # The vocabulary comes from task_status, not from a literal spelled here. This site
        # previously excluded only the settled-and-cancelled pair by name, omitting the
        # third stored value -- 27 tasks use it -- so a finished task counted as still
        # remaining in the number that feeds the tasks_done close gate.
        _settled = TASK_DONE_STATUSES + TASK_ABANDONED_STATUSES
        remaining = conn.execute(
            "SELECT COUNT(*) FROM business_tasks"
            f" WHERE work_order_id = ? AND status NOT IN ({sql_placeholders(_settled)})",
            (work_order_id, *_settled),
        ).fetchone()[0]
        # Task is being completed via event but not yet written directly; subtract 1
        # unless the projection already applied a prior completion for this task.
        if is_open(t_status):
            remaining -= 1

        task_index = (
            conn.execute(
                "SELECT COUNT(*) FROM business_tasks"
                " WHERE work_order_id = ? AND created_at <= ("
                "   SELECT created_at FROM business_tasks WHERE task_id = ?"
                ")",
                (work_order_id, task_id),
            ).fetchone()[0]
            - 1
        )

    # WO-FILESDB-C2: the context checkbox is no longer mutated on disk. Task status
    # lives in business_tasks (the task.completed event below + its projection); the
    # context artifact is a start-time briefing and live status comes from
    # `ds work-order tasks <id>`, not a read-modify-write of context.md.

    event_write_error: str | None = None
    completed_event_id: str | None = None
    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        _envelope = CanonicalEventEnvelope(
            event_type="task.completed",
            session_id=None,
            payload={
                "task_id": task_id,
                "work_order_id": work_order_id,
                "tasks_remaining": remaining,
            },
            timestamp=now,
            severity="info",
            trace={
                "domain": "sdlc",
                "project_id": t_project_id,
                "milestone_id": t_milestone_id,
                "work_order_id": work_order_id,
                "task_id": task_id,
                "attribution_status": "fully_attributed",
                **({"mcp_client": actor} if actor else {}),
            },
        ).to_dict()
        completed_event_id = _envelope.get("event_id")
        _spool_writer.write_event(_envelope)
    except Exception as _exc:
        event_write_error = f"{type(_exc).__name__}: {_exc}"[:200]

    # Materialize the task.completed event into the business_tasks read model now,
    # mirroring create_task/create_work_order. Without this, status stays 'pending'
    # in the read model (and `ds work-order tasks`) until an unrelated sync_tick()
    # runs — the WO-TASKDONE-SYNC defect.
    projection_error: str | None = None
    try:
        from core.projections.runner import sync_tick as _sync_tick

        _sync_tick()
    except Exception as _exc:
        projection_error = f"{type(_exc).__name__}: {_exc}"[:200]

    try:
        from core.sdlc.active_task import clear_active_task as _clear_active_task
        from core.sdlc.active_task import get_active_task as _get_active_task

        _active = _get_active_task()
        if _active is not None and _active.task_id == task_id:
            _clear_active_task()
    except Exception:
        pass

    # REPORT THE STATUS THE AUTHORITY HOLDS, not the one we asked for (issue #718).
    # Reporting only the two caught failures above would not have caught the defect that
    # motivated this work: event d441e451 reached business_canonical_events -- so
    # write_event succeeded -- and then failed a FOREIGN KEY constraint inside the
    # projection, where framework_engine_dispatch catches the handler error, dead-letters
    # it, and returns a ProjectionResult normally. NOTHING RAISED, and task c1698f88 has no
    # business_tasks row to this day while its caller was told "complete".
    #
    # Read-model lag is NOT the same failure as a lost write, and the two are separated
    # here deliberately. A projection that has simply not run yet (async deployment, or a
    # daemon owning the tick) will materialize this event on its next pass or on a rebuild,
    # because the event itself is durable -- that is pending, not failed. A projection that
    # queued this event for retry or dead-lettered it will NOT recover without
    # intervention. Only the second case is a false-done, so only it fails the call.
    observed_status: str | None = None
    read_back_error: str | None = None
    projection_stalled = False
    try:
        with _connect(db_path) as conn:
            _row = conn.execute(
                "SELECT status FROM business_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            observed_status = _row[0] if _row is not None else None
            if completed_event_id:
                projection_stalled = bool(
                    conn.execute(
                        "SELECT 1 FROM projection_dead_letter"
                        " WHERE event_id = ? AND status = 'active' LIMIT 1",
                        (completed_event_id,),
                    ).fetchone()
                    or conn.execute(
                        "SELECT 1 FROM projection_retry_queue WHERE event_id = ? LIMIT 1",
                        (completed_event_id,),
                    ).fetchone()
                )
    except Exception as _exc:
        # An older authority may predate these tables; never invent a verdict from a
        # failed read -- say the read failed and leave the judgement to the fields above.
        read_back_error = f"{type(_exc).__name__}: {_exc}"[:200]

    recorded = observed_status in TASK_DONE_STATUSES

    result: dict[str, Any] = {
        "ok": event_write_error is None and (recorded or not projection_stalled),
        "task_id": task_id,
        "work_order_id": work_order_id,
        "title": t_title,
        "status": observed_status or "unknown",
        "tasks_remaining": remaining,
        "task_index": task_index,
    }
    if event_write_error is not None:
        result["event_write_error"] = event_write_error
    if projection_error is not None:
        result["projection_error"] = projection_error
    if read_back_error is not None:
        result["read_back_error"] = read_back_error
    if not recorded and result["ok"]:
        result["read_model_pending"] = True
        result["note"] = (
            f"task.completed was recorded, but business_tasks still reports"
            f" {observed_status or 'no row'}. The read model will catch up on the next"
            " projection pass; `ds work-order tasks` reflects it only once it does."
        )
    if not result["ok"]:
        result["error"] = (
            f"Task {task_id} was NOT recorded as done: business_tasks reports"
            f" {observed_status or 'no row'}."
            + (
                " Its task.completed event is stuck in the projection --"
                " see `ds projection dead-letter list`."
                if projection_stalled
                else " The task.completed event could not be written."
            )
        )
    if result["ok"] and remaining == 0:
        result["all_tasks_complete"] = True
        result["suggested_action"] = (
            f"All tasks complete. Close work order: ds work-order close {work_order_id}"
        )
    # WO 80c0e61b: RECORD WHICH COMMITS THIS WORK ORDER OWNS, on EVERY task-done rather
    # than only the last. A delivery boundary is a time window, and two work orders worked
    # on in the same period have overlapping windows — measured, subtracting on them drops
    # commits that really do belong. Per-commit ownership is the only signal that separates
    # interleaved work, and it can only be captured while the work is happening.
    try:
        from core.work_orders.range_attribution import record_commit_ownership
        from core.work_orders.verify_executor import resolve_project_root

        _owned = record_commit_ownership(
            work_order_id,
            repo_root=resolve_project_root(work_order_id, db_path),
            db_path=db_path,
        )
        if _owned:
            result["commits_recorded"] = len(_owned)
    except Exception as _exc:  # noqa: BLE001 - finishing a task must not fail on bookkeeping
        result["commit_ownership_error"] = f"{type(_exc).__name__}: {_exc}"[:200]

    # WO-BOUNDARY-OPEN-END task 1, second half: pin the boundary when the LAST task is
    # done, not only at close.
    #
    # A work order is routinely verified BEFORE it is closed -- `ds work-order verify` is a
    # separate command an operator runs to decide whether to close at all. Without a stamp
    # here that verify still grades every commit since the work order started. Task 1 named
    # both halves; shipping only the close half was a false-done, caught by this work
    # order's own independent review.
    #
    # OUTSIDE the `with _connect(...)` block on purpose. The first attempt sat inside it,
    # so record_delivery_boundary_end opened a SECOND connection to the same SQLite file
    # while the outer transaction held it, the write failed, and a bare `except: pass`
    # swallowed it -- the stamp silently never happened. That is the ERROR HANDLING
    # HONESTY rule in this repo's own SDLC baseline, broken by the code enforcing it.
    #
    # Still best-effort, because finishing a task must not fail on bookkeeping -- but the
    # failure is REPORTED on the result now instead of vanishing.
    if result["ok"] and remaining == 0:
        try:
            from core.work_orders.delivery_boundary import record_delivery_boundary_end
            from core.work_orders.verify_executor import resolve_project_root

            _boundary = record_delivery_boundary_end(
                work_order_id,
                repo_root=resolve_project_root(work_order_id, db_path),
                db_path=db_path,
                now=now,
            )
            if _boundary.get("end_commit"):
                result["delivery_boundary_end"] = _boundary["end_commit"]
            elif _boundary.get("reason") or _boundary.get("end_record_error"):
                result["delivery_boundary_end_error"] = str(
                    _boundary.get("end_record_error") or _boundary.get("reason")
                )[:200]
        except Exception as exc:  # noqa: BLE001 - a task-done must not fail on bookkeeping
            result["delivery_boundary_end_error"] = f"{type(exc).__name__}: {exc}"[:200]

    return result


#: The three transitions between "working on it" and "it worked", and the event each emits.
#: Declared here rather than taken as a free string so a caller cannot invent a fourth.
_ADVANCE_EVENTS: dict[str, str] = {
    "in_review": "work_order.review_requested",
    "pushed": "work_order.pushed",
    "ci_issues": "work_order.ci_failed",
}


def advance_work_order(
    *,
    work_order_id: str,
    to: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
    note: str | None = None,
    actor: str | None = None,
    connection: sqlite3.Connection | None = None,
    request_id: str | None = None,
    strict_event: bool = False,
    deferred_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Move a work order to `in_review`, `pushed` or `ci_issues`.

    ONE FUNCTION FOR THREE TRANSITIONS, because they differ only in the event emitted and
    the status comes from the vocabulary either way. Three copies would be three places a
    status could be spelled inline, which is what `status_for` exists to prevent.

    THE PHASES RUN IN ORDER, and WORK_ORDER_TRANSITIONS says which move is next. This
    refused only terminal statuses, so a work order went created -> pushed in one command
    and its review phase was decorative. A terminal work order is still refused -- moving
    one would quietly reopen it, and `work_order.reopened` exists to say that out loud.

    ``actor``, when given, is an MCP client's name -- see ``start_task``'s docstring for
    why it is not ``session_id`` and lands in the emitted event's ``trace.mcp_client``
    instead.
    """
    if to not in _ADVANCE_EVENTS:
        return {
            "ok": False,
            "error": (
                f"{to!r} is not a transition this function performs."
                f" Valid: {', '.join(sorted(_ADVANCE_EVENTS))}."
                " Use start/block/unblock/close for the others."
            ),
        }

    db_path = _require_db(source_root, dream_studio_home)
    event_type = _ADVANCE_EVENTS[to]

    with nullcontext(connection) if connection is not None else _connect(db_path) as conn:
        row = conn.execute(
            "SELECT title, project_id, status FROM business_work_orders" " WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": f"Work order not found: {work_order_id}"}

        title, project_id, current = row[0], row[1], row[2]
        if current == to:
            return {"ok": True, "already": True, "work_order_id": work_order_id, "status": to}
        refusal = transition_refusal(work_order_id, current, to)
        if refusal:
            return {"ok": False, "error": refusal, "status": current}

        # THE LANES RUN BEFORE ANYTHING IS PUSHED. `pushed` means the work is on GitHub
        # waiting for Full CI; getting there with an open finding, an unanswered lane or no
        # review at all is pushing work the bench never cleared. The review records what
        # holds the work order; this is the one place that must read it -- a report nothing
        # is required to consult was the bench's own round-one finding against itself.
        if to == "pushed":
            from core.work_orders.review_answers import review_status

            review = review_status(work_order_id, db_path=db_path)
            if review["blocking"]:
                return {
                    "ok": False,
                    "error": (
                        f"Work order {work_order_id} cannot be pushed: its review still"
                        f" holds it -- {'; '.join(review['reasons'])}. Run `ds review"
                        f" --status --work-order {work_order_id}` for the detail."
                    ),
                    "review": {
                        "reasons": review["reasons"],
                        "unanswered": review["unanswered"],
                        "open_findings": [
                            {"lane": f.get("lane"), "reviewer": f.get("reviewer")}
                            for f in review["open_findings"]
                        ],
                    },
                }

        now = datetime.now(UTC).isoformat()
        # A CI FAILURE IS A BLOCKER, and BOTH writers must say so. This row is written
        # directly here and again by WorkOrderProjection on replay; if only the projection
        # raised the priority, the queue would order correctly after a rebuild and wrongly
        # until one happened -- which is the same two-writers-disagreeing shape the status
        # vocabulary exists to prevent, one column over.
        #
        # Derived, not chosen: main being red is a fact about the default branch, not a
        # judgement about urgency, and a level any writer may pick is `blocker` within a
        # week.
        if to == "ci_issues":
            conn.execute(
                "UPDATE business_work_orders"
                " SET status = ?, priority = 'blocker', updated_at = ?, last_updated_at = ?"
                " WHERE work_order_id = ?",
                (status_for(event_type, work_order=True), now, now, work_order_id),
            )
        else:
            conn.execute(
                "UPDATE business_work_orders"
                " SET status = ?, updated_at = ?, last_updated_at = ?"
                " WHERE work_order_id = ?",
                (status_for(event_type, work_order=True), now, now, work_order_id),
            )
        if connection is None:
            conn.commit()

    event_write_error: str | None = None
    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        _payload: dict[str, Any] = {
            "work_order_id": work_order_id,
            "title": title,
            "project_id": project_id,
            "from_status": current,
        }
        if note:
            _payload["note"] = note
        if request_id:
            _payload["board_request_id"] = request_id

        _write_or_defer_board_event(
            _spool_writer,
            CanonicalEventEnvelope(
                event_type=event_type,
                session_id=None,
                payload=_payload,
                timestamp=now,
                severity="warning" if to == "ci_issues" else "info",
                trace={
                    "domain": "sdlc",
                    "work_order_id": work_order_id,
                    "project_id": project_id,
                    "attribution_status": "fully_attributed",
                    **({"mcp_client": actor} if actor else {}),
                    **({"board_actor": actor} if actor and request_id else {}),
                },
            ).to_dict(),
            deferred_events,
        )
    except Exception as _exc:
        event_write_error = f"{type(_exc).__name__}: {_exc}"[:200]

    if event_write_error and strict_event:
        return {"ok": False, "error": f"work order event was not emitted: {event_write_error}"}

    return {
        "ok": True,
        "work_order_id": work_order_id,
        "title": title,
        "status": to,
        "from_status": current,
        **({"event_write_error": event_write_error} if event_write_error else {}),
    }


def block_work_order(
    *,
    work_order_id: str,
    reason: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
    connection: sqlite3.Connection | None = None,
    actor: str | None = None,
    request_id: str | None = None,
    strict_event: bool = False,
    deferred_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Block a work order from whatever open phase it is in, remembering which.

    UNBLOCK RETURNS HERE. It sent every work order to `in_progress`, so one blocked while
    `pushed` came back with its review and its push erased, and the watcher -- which looks
    for work at `pushed` -- never found it again. The phase travels on the event as
    `from_status`, so a replay rebuilds it.
    """
    db_path = _require_db(source_root, dream_studio_home)
    with nullcontext(connection) if connection is not None else _connect(db_path) as conn:
        wo_row = conn.execute(
            "SELECT work_order_id, title, project_id, status FROM business_work_orders"
            " WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if wo_row is None:
            return {"ok": False, "error": f"Work order not found: {work_order_id}"}

        _, title, project_id, current = wo_row
        if current not in BLOCKABLE_WORK_ORDER_STATUSES:
            return {
                "ok": False,
                "error": (
                    f"Work order {work_order_id} is {current}; only an open phase"
                    f" ({', '.join(BLOCKABLE_WORK_ORDER_STATUSES)}) can be blocked."
                ),
                "status": current,
            }
        now = datetime.now(UTC).isoformat()

        remembered = ", blocked_from_status = ?" if remembers_block_phase(conn) else ""
        conn.execute(
            "UPDATE business_work_orders"
            " SET status = ?, blocked_at = ?, block_reason = ?,"
            f" updated_at = ?, last_updated_at = ?{remembered}"
            " WHERE work_order_id = ?",
            (
                status_for("work_order.blocked", work_order=True),
                now,
                reason,
                now,
                now,
                *((current,) if remembered else ()),
                work_order_id,
            ),
        )

        try:
            import spool.writer as _spool_writer

            from canonical.events.envelope import CanonicalEventEnvelope

            _write_or_defer_board_event(
                _spool_writer,
                CanonicalEventEnvelope(
                    event_type="work_order.blocked",
                    session_id=None,
                    payload={
                        "work_order_id": work_order_id,
                        "title": title,
                        "project_id": project_id,
                        "reason": reason,
                        "from_status": current,
                        **({"board_request_id": request_id} if request_id else {}),
                    },
                    timestamp=now,
                    severity="warning",
                    trace={
                        "domain": "sdlc",
                        "work_order_id": work_order_id,
                        "project_id": project_id,
                        "attribution_status": "fully_attributed",
                        **({"board_actor": actor} if actor else {}),
                    },
                ).to_dict(),
                deferred_events,
            )
        except Exception:
            if strict_event:
                raise

    return {
        "ok": True,
        "work_order_id": work_order_id,
        "status": "blocked",
        "block_reason": reason,
        "from_status": current,
    }


def delete_work_order(
    *,
    work_order_id: str,
    reason: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    """Delete a work order from any phase, and delete its tasks with it.

    The row stays. ``deleted`` means it should not be worked and should not count as
    open. The reason is the operator's, stored on ``work_order.deleted`` and on an
    ``operator_decision`` artifact. Tasks are not marked done: each one emits
    ``task.deleted`` carrying the status it held, so a replay can tell a finished
    task from one that was never done.
    """
    message = reason.strip()
    if not message:
        return {"ok": False, "error": "Deleting a work order needs the operator's reason."}

    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        wo_row = conn.execute(
            "SELECT work_order_id, title, project_id, milestone_id, status"
            " FROM business_work_orders WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if wo_row is None:
            return {"ok": False, "error": f"Work order not found: {work_order_id}"}

        _, title, project_id, milestone_id, current = wo_row
        if current == status_for("work_order.deleted", work_order=True):
            return {
                "ok": False,
                "error": f"Work order {work_order_id} is already deleted.",
                "status": current,
            }

        task_rows = conn.execute(
            "SELECT task_id, status, project_id FROM business_tasks WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchall()

        now = datetime.now(UTC).isoformat()
        deleted = status_for("work_order.deleted", work_order=True)
        task_deleted = status_for("task.deleted")
        conn.execute(
            "UPDATE business_tasks SET status = ?, updated_at = ?"
            " WHERE work_order_id = ? AND status != ?",
            (task_deleted, now, work_order_id, task_deleted),
        )
        landed = conn.execute(
            "UPDATE business_work_orders"
            " SET status = ?, updated_at = ?, last_updated_at = ?"
            " WHERE work_order_id = ? AND status != ?",
            (deleted, now, now, work_order_id, deleted),
        ).rowcount
        if not landed:
            return {
                "ok": False,
                "error": f"Work order {work_order_id} changed while it was being deleted.",
                "status": current,
            }

        artifact_error = _record_operator_words(
            conn,
            work_order_id,
            instance_key="delete",
            body={
                "decision": "delete",
                "message": message,
                "from_status": current,
                "recorded_at": now,
            },
        )

    event_write_error = _emit_delete_events(
        work_order_id=work_order_id,
        title=title,
        project_id=project_id,
        milestone_id=milestone_id,
        from_status=current,
        reason=message,
        tasks=[
            (task_id, task_status, task_project) for task_id, task_status, task_project in task_rows
        ],
        now=now,
    )
    tasks_deleted = [
        {"task_id": task_id, "from_status": task_status}
        for task_id, task_status, _task_project in task_rows
        if task_status != status_for("task.deleted")
    ]
    return {
        "ok": event_write_error is None,
        "work_order_id": work_order_id,
        "title": title,
        "status": "deleted",
        "from_status": current,
        "reason": message,
        "tasks_deleted": tasks_deleted,
        **({"artifact_error": artifact_error} if artifact_error else {}),
        **({"event_write_error": event_write_error} if event_write_error else {}),
    }


def _record_operator_words(
    conn: Any,
    work_order_id: str,
    *,
    instance_key: str,
    body: dict[str, Any],
) -> str | None:
    """Keep the operator's words on the work order, beside the event that carries them."""
    try:
        import json as _json

        from core.work_orders.artifacts import set_wo_artifact

        set_wo_artifact(
            work_order_id,
            "operator_decision",
            _json.dumps(body),
            instance_key=instance_key,
            conn=conn,
        )
    except Exception as exc:  # noqa: BLE001 - the event is the record; the artifact is a copy
        return f"{type(exc).__name__}: {exc}"[:200]
    return None


def _emit_delete_events(
    *,
    work_order_id: str,
    title: str,
    project_id: str | None,
    milestone_id: str | None,
    from_status: str,
    reason: str,
    tasks: list[tuple[Any, Any, Any]],
    now: str,
) -> str | None:
    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        for task_id, task_status, task_project in tasks:
            if task_status == status_for("task.deleted"):
                continue
            _spool_writer.write_event(
                CanonicalEventEnvelope(
                    event_type="task.deleted",
                    session_id=None,
                    payload={
                        "task_id": task_id,
                        "work_order_id": work_order_id,
                        "project_id": task_project or project_id,
                        "from_status": task_status,
                        "deletion_context": "operator_work_order_delete",
                    },
                    timestamp=now,
                    severity="info",
                    trace={
                        "domain": "sdlc",
                        "project_id": task_project or project_id,
                        "milestone_id": milestone_id,
                        "work_order_id": work_order_id,
                        "task_id": task_id,
                        "attribution_status": "fully_attributed",
                    },
                ).to_dict()
            )
        _spool_writer.write_event(
            CanonicalEventEnvelope(
                event_type="work_order.deleted",
                session_id=None,
                payload={
                    "work_order_id": work_order_id,
                    "title": title,
                    "project_id": project_id,
                    "from_status": from_status,
                    "reason": reason,
                    "deletion_context": "operator",
                },
                timestamp=now,
                severity="info",
                trace={
                    "domain": "sdlc",
                    "project_id": project_id,
                    "milestone_id": milestone_id,
                    "work_order_id": work_order_id,
                    "attribution_status": "fully_attributed",
                },
            ).to_dict()
        )
    except (
        Exception
    ) as exc:  # noqa: BLE001 - the caller reports a spool failure; it does not hide it
        return f"{type(exc).__name__}: {exc}"[:200]
    return None


def unblock_work_order(
    *,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
    connection: sqlite3.Connection | None = None,
    actor: str | None = None,
    request_id: str | None = None,
    strict_event: bool = False,
    deferred_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    db_path = _require_db(source_root, dream_studio_home)
    with nullcontext(connection) if connection is not None else _connect(db_path) as conn:
        wo_row = conn.execute(
            "SELECT work_order_id, title, status, project_id FROM business_work_orders"
            " WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if wo_row is None:
            return {"ok": False, "error": f"Work order not found: {work_order_id}"}

        _, title, wo_status, project_id = wo_row
        if wo_status != "blocked":
            return {
                "ok": False,
                "error": f"Work order is not blocked (status: {wo_status})",
            }

        # BACK TO THE PHASE IT WAS BLOCKED FROM. A work order blocked before migration 158
        # recorded none and returns to `in_progress`, which is what unblock always did.
        remembers = remembers_block_phase(conn)
        back_to = None
        if remembers:
            back_to = conn.execute(
                "SELECT blocked_from_status FROM business_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()[0]
        if back_to not in BLOCKABLE_WORK_ORDER_STATUSES:
            back_to = status_for("work_order.unblocked", work_order=True)

        now = datetime.now(UTC).isoformat()

        cleared = ", blocked_from_status = NULL" if remembers else ""
        conn.execute(
            "UPDATE business_work_orders"
            " SET status = ?, unblocked_at = ?, block_reason = NULL,"
            f" updated_at = ?, last_updated_at = ?{cleared}"
            " WHERE work_order_id = ?",
            (back_to, now, now, now, work_order_id),
        )

    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        _write_or_defer_board_event(
            _spool_writer,
            CanonicalEventEnvelope(
                event_type="work_order.unblocked",
                session_id=None,
                payload={
                    "work_order_id": work_order_id,
                    "title": title,
                    "project_id": project_id,
                    "to_status": back_to,
                    **({"board_request_id": request_id} if request_id else {}),
                },
                timestamp=now,
                severity="info",
                trace={
                    "domain": "sdlc",
                    "work_order_id": work_order_id,
                    "project_id": project_id,
                    "attribution_status": "fully_attributed",
                    **({"board_actor": actor} if actor else {}),
                },
            ).to_dict(),
            deferred_events,
        )
    except Exception:
        if strict_event:
            raise

    return {
        "ok": True,
        "work_order_id": work_order_id,
        "status": back_to,
    }


def reopen_work_order(
    *,
    work_order_id: str,
    reason: str = "",
    source_root: Path | None = None,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    """Set a closed work order back to in_progress (designated business-state writer).

    Used by the outcome eval (core/eval/runner.py) when a closed WO's symptom
    regresses after close. Keeping this UPDATE in the work-order mutation layer —
    rather than writing business_work_orders from the eval layer — respects the
    authority boundary (dependency Rule 3: the work-order layer is the designated
    writer of business_* state). Emits ``work_order.reopened`` and syncs the read
    model, mirroring block/unblock.
    """
    db_path = _require_db(source_root or Path.cwd(), dream_studio_home)
    with _connect(db_path) as conn:
        wo_row = conn.execute(
            "SELECT work_order_id, title, status, project_id FROM business_work_orders"
            " WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if wo_row is None:
            return {"ok": False, "error": f"Work order not found: {work_order_id}"}

        _, title, prev_status, project_id = wo_row
        # ONLY WHAT IS CLOSED REOPENS. This accepted any status, so "reopening" a work
        # order sitting at `in_review` or `pushed` sent it back to `in_progress` -- a
        # backwards move the phase order does not allow, spelled as an event that claims the
        # work had finished.
        if prev_status != "closed":
            return {
                "ok": False,
                "error": (
                    f"Work order {work_order_id} is {prev_status}; only a closed work order"
                    " reopens."
                ),
                "status": prev_status,
            }
        now = datetime.now(UTC).isoformat()

        conn.execute(
            "UPDATE business_work_orders"
            " SET status = ?, updated_at = ?, last_updated_at = ?"
            " WHERE work_order_id = ?",
            (status_for("work_order.reopened", work_order=True), now, now, work_order_id),
        )

    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        _spool_writer.write_event(
            CanonicalEventEnvelope(
                event_type="work_order.reopened",
                session_id=None,
                payload={
                    "work_order_id": work_order_id,
                    "title": title,
                    "project_id": project_id,
                    "previous_status": prev_status,
                    "reason": reason,
                },
                timestamp=now,
                severity="warning",
                trace={
                    "domain": "sdlc",
                    "work_order_id": work_order_id,
                    "project_id": project_id,
                    "attribution_status": "fully_attributed",
                },
            ).to_dict()
        )
    except Exception:
        pass

    try:
        from core.projections.runner import sync_tick as _sync_tick

        _sync_tick()
    except Exception:
        pass

    return {
        "ok": True,
        "work_order_id": work_order_id,
        "status": "in_progress",
        "previous_status": prev_status,
    }


#: A plain directory or file name with no separator -- ``docs``, ``schemas``, ``tests``.
#: Kept deliberately narrow so a fragment of prose swept into the clause cannot pass as a
#: path. Mirrored by ``runtime.lib.enforcement._is_boundary_path``; the two are held in step
#: by tests/unit/test_boundary_keeps_bare_directories.py, because a producer that emits what
#: the consumer discards is the exact failure this pair exists to prevent.
_BARE_PATH_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


def _is_boundary_path(part: str) -> bool:
    """Whether a comma-separated boundary entry names a path rather than prose."""
    if not part:
        return False
    return "/" in part or "." in part or bool(_BARE_PATH_NAME.match(part))


def compose_module_boundary(description: str, module_boundary: str | list[str] | None) -> str:
    """Put the boundary into the description in the exact form the parser reads.

    ``runtime.lib.enforcement.boundary_globs`` searches for a literal ``Module boundary:``
    clause and keeps the comma-separated parts that look like paths. Composing the clause
    here means the producer emits precisely what the consumer parses, instead of an author
    recalling a literal documented nowhere -- which is why 0 of 25 in-progress work orders
    on the live authority carried one, and why edit attribution had no choice but to guess.

    A BARE TOP-LEVEL DIRECTORY IS A PATH. The filter here used to require ``/`` or ``.``,
    so ``docs``, ``schemas``, ``config``, ``tests`` and ``dist`` were dropped on the way in,
    silently and with nothing said to the author. A work order declaring
    ``--module-boundary "core/gates, docs, tests"`` was stored owning only ``core/gates``;
    its own edits under ``docs/`` then matched no boundary it declared, so the stop hook
    attributed them to whichever OTHER in-progress work orders happened to spell a covering
    path, and demanded an authority write against work orders the session never touched.
    Observed on the live authority: a boundary of 15 declared paths stored as 12. That is
    precisely the "looks declared and matches nothing" failure the guard below names.

    Whitespace is not the discriminator either -- an absolute path on this operator's
    machine contains a space (``C:/Users/<given name>/.codex/config.toml``), and six such
    entries on a live work order would be lost by a no-spaces rule. The placeholder is
    spelled with angle brackets rather than a name, because two guards disagree about what
    a safe example looks like. The publication rule exempts a user segment beginning with
    the word Example OR with ``<``; the scrubbed-path test in
    test_install_bootstrap_sqlite_authority forbids that same Example-named home path
    outright. A path named after the example user satisfies the first and fails the second
    -- which is exactly how one got here, and how main's Full CI went red for three merges
    while every PR smoke stayed green, the publication suite being post-merge only. The
    bracketed form passes both guards and keeps the space the example exists to demonstrate.

    An already-present clause is left alone: a caller who wrote it by hand is not
    second-guessed, and re-composing would duplicate it.
    """
    if not module_boundary:
        return description
    if "Module boundary:" in (description or ""):
        return description
    parts = (
        [p.strip() for p in module_boundary.split(",")]
        if isinstance(module_boundary, str)
        else [str(p).strip() for p in module_boundary]
    )
    usable = [p for p in parts if _is_boundary_path(p)]
    if not usable:
        # Nothing the parser would keep. Silently storing an unparseable boundary would
        # look declared and match nothing -- the failure this function exists to end.
        return description
    clause = "Module boundary: " + ", ".join(usable) + "."
    body = (description or "").rstrip()
    if not body:
        return clause
    separator = chr(10) * 2
    return body + separator + clause


def _unverified_claim_note(description: str) -> str | None:
    """Asserted absences in a description that cite nothing, as one operator-facing line.

    Operator ruling 2026-08-28: "those gates need to be adjusted so that you have to look
    without assuming."

    Stamped at the moment a claim ENTERS the authority, because that is when it is cheap to
    settle. One work order in this session was registered claiming an unprojectable event
    "retries forever and blocks the queue"; the projection framework already dead-lettered
    after max retries, the live engine demonstrated it while the registration was being
    written, and the task had to be retitled "NO WORK NEEDED". A single command would have
    prevented it.

    ADVISORY BY DESIGN. It never blocks: a defect must always be registerable, and refusing
    a registration would trade a small error for a large one. It returns a note the caller
    surfaces, so an unchecked assertion is visible rather than indistinguishable from a
    verified one.
    """
    try:
        from core.gates.unverified_claims import audit_claims

        report = audit_claims(description or "")
        if report.passed:
            return None
        triggers = ", ".join(sorted({c.trigger.lower() for c in report.unverified}))
        return (
            f"{len(report.unverified)} asserted absence(s) cite nothing ({triggers}). "
            "These are claims about the existing system -- run the check and paste what it "
            "said, or the claim reads as fact and nothing downstream questions it."
        )
    except Exception:
        return None  # an advisory note must never break a registration


#: The shortest real work-order description on the live authority is 81 characters
#: (592 of them, measured 2026-09-21). 60 refuses none of those and still stops a
#: title pasted into the description field.
_MIN_DESCRIPTION_CHARS = 60


def create_work_order(
    *,
    project_id: str,
    milestone_id: str | None = None,
    title: str,
    description: str = "",
    work_order_type: str | None = None,
    priority: str = DEFAULT_WORK_ORDER_PRIORITY,
    originating_symptom: str | None = None,
    module_boundary: str | list[str] | None = None,
    source_root: Path,
    dream_studio_home: Path | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """Emit a work_order.created event; WorkOrderProjection materializes the row.

    ``actor``, when given, is an MCP client's name -- see ``start_task``'s docstring
    for why this is not ``session_id``. Lands in the emitted event's
    ``trace.mcp_client``; absent for a terminal/CLI caller.

    ``module_boundary`` is the paths this work order owns, and passing it is how edit
    attribution stops guessing. The boundary is read back by
    ``runtime.lib.enforcement.boundary_globs``, which searches the DESCRIPTION for a
    literal ``Module boundary:`` clause -- there is no column for it. Nothing required
    that clause and nothing composed it, so on the live authority 0 of 25 in-progress
    work orders carried one. With no boundary to match, attribution falls back to the
    most recently started work order, which in a project with one open work order stamps
    every edit in that repo with it regardless of subject. The operator's report:
    switching projects, editing one unrelated file, and being blocked by a stop hook
    demanding an authority write against someone else's research work order --
    repeatedly, until bypassing became routine.

    So the clause is COMPOSED HERE from an argument rather than remembered by an author.
    A rule enforced by a regex over prose that no door produces is not a rule; it is a
    hope. Passing a list or a comma-separated string both work; the stored form is the
    one the parser reads, asserted by a test that runs the real parser over the real
    composed description.

    Pure event emitter — no direct INSERT to business_work_orders. The
    WorkOrderProjection daemon (5-second poll or synchronous tick) materializes
    the row from the canonical event. Cross-session reads are unaffected; the
    daemon runs between scope and start sessions.

    Returns::

        {"ok": True, "work_order_id": str, "project_id": str,
         "milestone_id": str | None, "title": str, "status": "created"}

    or on missing project::

        {"ok": False, "error": "Project not found: <id>"}
    """

    if milestone_id is None:
        return {
            "ok": False,
            "error": "milestone_id is required: every work order must belong to a milestone",
        }

    # REFUSED HERE, BECAUSE THE COLUMN CANNOT REFUSE OUT LOUD. Migration 157 puts a CHECK
    # on priority, but the projection inserts with INSERT OR IGNORE -- so a value the CHECK
    # rejects does not raise: SQLite skips the row. Measured: a work order created with
    # `priority="urgent"` produced no row at all, no error, and no trace. A work order that
    # silently does not exist is worse than one carrying a wrong label, and the CHECK is the
    # last line of defence rather than the one that reports.
    if priority not in WORK_ORDER_PRIORITIES:
        return {
            "ok": False,
            "error": (
                f"priority {priority!r} is not one the platform declares."
                f" Valid: {', '.join(WORK_ORDER_PRIORITIES)}."
                " The queue sorts on this, so an unrecognised value is not a label that"
                " reads oddly -- it decides when the work is picked up."
            ),
        }

    # REFUSED HERE TOO, for the same reason priority is: the column that would catch it
    # cannot refuse out loud. `start_work_order` (start_brief.py) already refuses an
    # "Unrecognized work order type" -- but only once the work order has already been
    # created, carries tasks, and someone tries to start it. A type nobody can start
    # should never have been written, the same way a priority nobody sorts by never is.
    # What start accepts is a seeded business_work_order_types row OR a type the registry
    # declares (it derives the profile), so a type that passes this check can be started.
    # The type registry (core.work_orders.type_registry) is the one declared set both
    # doors now read -- `work_order_type=None` is a
    # different, already-handled question (start_brief.py's own "has no type assigned"),
    # so only a NAMED, unrecognized type is refused here.
    declared_types = work_order_type_names()
    if work_order_type and work_order_type not in declared_types:
        return {
            "ok": False,
            "error": (
                f"work_order_type {work_order_type!r} is not one the platform declares."
                f" Valid: {', '.join(declared_types)}."
            ),
        }

    # THE WORK ORDER IS A PROMPT, NOT A LABEL. Each layer of project -> milestone ->
    # work order -> task holds the prompt for the layer below it: a task is a specific
    # instruction, and the work order is the goal those instructions add up to. A work
    # order with only a title breaks that chain in the middle, and the task then has to
    # re-derive an intent nobody wrote down.
    #
    # Measured on the authority 2026-09-21: 446 of 1,038 work orders had no description
    # at all. On the five projects OUTSIDE this repo it ran 78% to 100% empty, against
    # 30% here -- and one of those five is 0% empty at every layer, so the design works
    # when it is filled. The difference between that project and the rest is not
    # discipline; it is that nothing ever asked.
    #
    # The floor comes from the same measurement rather than from taste: of the 592 real
    # descriptions the shortest is 81 characters, so 60 refuses none of them and stops
    # a title pasted twice. It is deliberately a floor and not a rubric -- a check that
    # judged prompt quality would be arguing with the author, and this only refuses an
    # absence.
    _description = (description or "").strip()
    if len(_description) < _MIN_DESCRIPTION_CHARS:
        return {
            "ok": False,
            "error": (
                "description is required: a work order is the prompt for the tasks under"
                f" it, so it must say what is being done and why (at least"
                f" {_MIN_DESCRIPTION_CHARS} characters; got {len(_description)})."
                " The module boundary is composed in separately and does not count."
            ),
        }

    db_path = _require_db(source_root, dream_studio_home)
    work_order_id = str(uuid.uuid4())
    now = datetime.now(UTC).isoformat()
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT project_id FROM business_projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": f"Project not found: {project_id}"}
        ms_row = conn.execute(
            "SELECT milestone_id FROM business_milestones WHERE milestone_id = ?",
            (milestone_id,),
        ).fetchone()
        if ms_row is None:
            return {"ok": False, "error": f"Milestone not found: {milestone_id}"}

    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        _payload: dict[str, Any] = {
            "title": title,
            "status": "created",
            "type": work_order_type or "",
            # IN THE PAYLOAD, not only in the signature. `description` was accepted by
            # this door, left out of the payload and never read by the projection -- 443
            # of 920 work orders stored an empty one. A field that stops at any layer is
            # indistinguishable from a field nobody set, and this one is what the queue
            # sorts on.
            "priority": priority,
        }
        if originating_symptom is not None:
            _payload["originating_symptom"] = originating_symptom
        # Carry the description, with the module boundary composed into it. Neither the
        # payload nor the projection handled description before, so the field the CLI
        # advertises was accepted and silently dropped -- and the boundary that lives
        # inside it could never be declared, which is why attribution had to guess.
        from core.work_orders.feature_review_process import compose_policy

        _payload["description"] = compose_policy(
            compose_module_boundary(description, module_boundary), work_order_type, priority
        )
        _spool_writer.write_event(
            CanonicalEventEnvelope(
                event_type="work_order.created",
                session_id=None,
                payload=_payload,
                timestamp=now,
                severity="info",
                trace={
                    "domain": "sdlc",
                    "project_id": project_id,
                    "milestone_id": milestone_id,
                    "work_order_id": work_order_id,
                    "attribution_status": "fully_attributed",
                    **({"mcp_client": actor} if actor else {}),
                },
            ).to_dict()
        )
    except Exception:
        pass

    try:
        from core.projections.runner import sync_tick as _sync_tick

        _sync_tick()
    except Exception:
        pass

    _claim_note = _unverified_claim_note(description)
    return {
        "ok": True,
        "work_order_id": work_order_id,
        "project_id": project_id,
        "milestone_id": milestone_id,
        "title": title,
        "status": "created",
        **({"unverified_claims": _claim_note} if _claim_note else {}),
    }


def create_task(
    *,
    work_order_id: str,
    project_id: str,
    title: str,
    description: str = "",
    acceptance_criteria: str | None = None,
    why: str | None = None,
    carried_from: str | None = None,
    source_root: Path,
    dream_studio_home: Path | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """Insert a new task row with status 'pending'.

    Returns::

        {"ok": True, "task_id": str, "work_order_id": str,
         "title": str, "status": "pending"}

    or on missing work order::

        {"ok": False, "error": "Work order not found: <id>"}

    or when the task carries nothing anyone can check::

        {"ok": False, "error": ..., "refusals": [...], "remedy": ...}

    `why` declares, in at least 20 characters, why this claim cannot be computed; it is
    COMPOSED INTO the description here so the declaration is auditable on the row rather
    than spent at the door. `carried_from` names the task this one is a move of, which is
    the one case the floor cannot apply to -- see below.

    ``actor``, when given, is an MCP client's name -- see ``start_task``'s docstring for
    why it is not ``session_id`` and lands in the emitted event's ``trace.mcp_client``
    instead.
    """

    # A TASK IS A PROMPT, and its acceptance criterion is how the prompt says it is done.
    # The round table has refused a criterion-less task at the CLI door since #706, and
    # 43% of the tasks created in the month after still arrived with none -- because this
    # is the OTHER door, the one this module's own docstring tells skills, workflows and
    # hooks to import directly. A check wired to one of two writers holds for whichever
    # writer the author happened to use.
    #
    # Only the Warden's lane runs here, not the whole round table: whether a criterion
    # exists and can be run is a property of the text and needs no database, no sibling
    # titles and no repo. The richer verdict stays at the CLI, where that context exists.
    # The PREDICATE is imported rather than restated -- one definition, and the door that
    # admits agrees with the door that files by construction.
    #
    # `carried_from` is the single exemption, and it is a move rather than an authoring:
    # `carry_over` re-files an EXISTING task under a new work order, so refusing it would
    # not raise the floor -- it would delete a task already in the authority because
    # somebody else failed to write it a criterion. Named, so the exemption is visible.
    if carried_from is None:
        from core.work_orders.admission import compose_declared_reason, criterion_refusal

        _refusal = criterion_refusal(acceptance_criteria, why=why, description=description)
        if _refusal is not None:
            return {
                "ok": False,
                "error": "a task nobody can check cannot be filed",
                "refusals": [_refusal],
                "remedy": (
                    "pass acceptance_criteria with a TEST-CHECK / SQL-CHECK / API-CHECK"
                    " naming something that exists, or why='<20+ characters saying why"
                    " this claim cannot be computed>'"
                ),
            }
        if not acceptance_criteria and why:
            # THE DECLARATION IS PERSISTED, NOT SPENT. A reason that admits a task and
            # then reaches only stdout is a bare bypass with a nicer spelling (#706), and
            # the criteria ratchet counts a task as declared only when the marker is on
            # the row. One composer, called from the door every author reaches.
            description = compose_declared_reason(description, why)

    db_path = _require_db(source_root, dream_studio_home)
    task_id = str(uuid.uuid4())
    now = datetime.now(UTC).isoformat()
    milestone_id: str | None = None
    with _connect(db_path) as conn:
        wo_row = conn.execute(
            "SELECT work_order_id, milestone_id FROM business_work_orders WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if wo_row is not None:
            milestone_id = wo_row[1]
        # If wo_row is None the work order was just emitted as an event but not yet
        # materialized by the ProjectionRunner. Proceed with milestone_id=None — it
        # enriches the trace only and does not affect task creation correctness.

    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        _spool_writer.write_event(
            CanonicalEventEnvelope(
                event_type="task.created",
                session_id=None,
                payload={
                    "title": title,
                    "description": description,
                    "acceptance_criteria": acceptance_criteria,
                    "status": "created",
                },
                timestamp=now,
                severity="info",
                trace={
                    "domain": "sdlc",
                    "project_id": project_id,
                    "milestone_id": milestone_id,
                    "work_order_id": work_order_id,
                    "task_id": task_id,
                    "attribution_status": "fully_attributed",
                    **({"mcp_client": actor} if actor else {}),
                },
            ).to_dict()
        )
    except Exception:
        pass

    try:
        from core.projections.runner import sync_tick as _sync_tick

        _sync_tick()
    except Exception:
        pass

    _claim_note = _unverified_claim_note(description)
    result: dict[str, Any] = {
        "ok": True,
        "task_id": task_id,
        "work_order_id": work_order_id,
        "title": title,
        "status": "pending",
        **({"unverified_claims": _claim_note} if _claim_note else {}),
    }
    if acceptance_criteria is not None:
        result["acceptance_criteria"] = acceptance_criteria
    return result


def add_task(
    *,
    work_order_id: str,
    title: str,
    description: str = "",
    acceptance_criteria: str | None = None,
    why: str | None = None,
    project_id: str | None = None,
    source_root: Path,
    dream_studio_home: Path | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """Admit and create a task under `work_order_id` -- the FULL round-table admission
    (Warden + Surveyor + Herald), not just `create_task()`'s own Warden-only floor.

    PULLED OUT OF THE CLI DOOR, not written fresh. `interfaces/cli/commands/
    work_order_query.py`'s `_work_order_add_task`/`_admit_or_report` already did this --
    read the work order's description and open sibling tasks, run `admit_task()` with
    that context, then call `create_task()` -- but only the CLI reached it.
    `ds_work_order_add_task` (MCP) calling `create_task()` directly would give an
    MCP-created task a THINNER gate than the CLI's own door: the Warden floor
    (criterion-or-declared-reason) `create_task()` already runs, but not the Surveyor's
    boundary check or the Herald's duplicate-title/shared-criterion check, both of which
    need the context only this function gathers. One admission door, reached from both.

    `project_id`, when omitted, is read from the work order row -- tolerating a work
    order that has been emitted but not yet projected, the same way `create_task()`
    itself does. Admission's own context (description, sibling titles) degrades to
    empty when the row cannot be read yet, rather than refusing for a reason that has
    nothing to do with the task -- the same tolerance the CLI door already extends.

    Returns `create_task()`'s own shape on success, with an added `"unknowns"` key when
    admission observed something worth surfacing (e.g. the Surveyor could not determine
    a boundary) -- the CLI prints these as `NOTED (<lane>): <reason>` lines; a caller
    with no terminal to print to gets them in the response instead. On refusal:
    `{"ok": False, "error": "the round table refused to file this task", "refusals":
    [...], "unknowns": [...], "remedy": "..."}`. On an unresolvable project id:
    `{"ok": False, "error": "Work order <id> is not projected yet..."}`.

    ``actor``, when given, is an MCP client's name -- see ``start_task``'s docstring for
    why it is not ``session_id``; passed straight through to `create_task()`.
    """
    from core.work_orders.admission import admit_task, paths_named

    # ADMISSION RUNS FIRST, before requiring the authority to even exist. The Warden's
    # lane needs no database -- whether a criterion is executable is a property of the
    # text -- so a criterion-less task is refused the same way with no authority at all
    # as it is against a real one. _require_db() would raise before admission got a
    # chance to run at all, turning "no authority" into the error instead of "no
    # criterion" -- caught by test_the_cli_refuses_a_criterion_less_task_without_a_
    # declared_reason, which runs against a tmp_path with no studio.db. The lanes that
    # DO need context (boundary, sibling titles) degrade to quiet below, same as they
    # always have.
    from interfaces.cli.ds import resolve_installed_runtime_paths as _resolve_paths

    wo_description = ""
    existing_titles: list[str] = []
    existing_criteria: dict[str, str] = {}
    try:
        _context_db_path = _resolve_paths(
            source_root=source_root, dream_studio_home=dream_studio_home
        ).sqlite_path
        from core.config.database import connect_existing

        # Read-only and non-creating: a vanished authority is not brought back by a read
        # of a work order's context under a long-running MCP server.
        conn = connect_existing(_context_db_path, read_only=True)
        try:
            row = conn.execute(
                "SELECT description FROM business_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            wo_description = (row[0] if row else "") or ""
            _rows = conn.execute(
                "SELECT title, acceptance_criteria, status FROM business_tasks"
                " WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchall()
            existing_titles = [r[0] or "" for r in _rows]
            existing_criteria = {
                (r[1] or "").strip(): (r[0] or "")
                for r in _rows
                if (r[2] or "") in ("pending", "in_progress") and (r[1] or "").strip()
            }
        finally:
            conn.close()
    except Exception:
        wo_description, existing_titles, existing_criteria = "", [], {}

    verdict = admit_task(
        title=title,
        acceptance_criteria=acceptance_criteria,
        why=why,
        work_order_description=wo_description,
        existing_titles=existing_titles,
        existing_criteria=existing_criteria,
        target_paths=paths_named(f"{title} {description}", repo_root=source_root),
    )
    if not verdict["admitted"]:
        return {
            "ok": False,
            "error": "the round table refused to file this task",
            "refusals": verdict["refusals"],
            "unknowns": verdict["unknowns"],
            "remedy": (
                "pass acceptance_criteria with a TEST-CHECK / SQL-CHECK / API-CHECK"
                " naming something that exists, or why='<20+ characters saying why this"
                " claim cannot be computed>'"
            ),
        }

    if project_id is None:
        from core.work_orders.queries import work_order_project

        project_id = work_order_project(
            work_order_id,
            db_path=_resolve_paths(
                source_root=source_root, dream_studio_home=dream_studio_home
            ).sqlite_path,
        )
        if project_id is None:
            return {
                "ok": False,
                "error": (
                    f"Work order {work_order_id} is not projected yet, so its project"
                    " could not be read. Pass project_id explicitly."
                ),
            }

    result = create_task(
        work_order_id=work_order_id,
        project_id=project_id,
        title=title,
        description=description,
        acceptance_criteria=acceptance_criteria,
        why=why,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
        actor=actor,
    )
    if result.get("ok") and verdict["unknowns"]:
        result["unknowns"] = verdict["unknowns"]
    return result


def set_originating_symptom(
    *,
    work_order_id: str,
    symptom: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    """Set or update the originating_symptom on an existing work order.

    Direct UPDATE — used for post-creation backfills and defect WOs registered
    before the symptom was known. Emits no spool event (the field is metadata,
    not a lifecycle transition).

    Returns ``{"ok": True, "work_order_id": str}`` or ``{"ok": False, "error": ...}``.
    """
    db_path = _require_db(source_root, dream_studio_home)
    now = datetime.now(UTC).isoformat()
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT work_order_id FROM business_work_orders WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": f"Work order not found: {work_order_id}"}
        conn.execute(
            "UPDATE business_work_orders SET originating_symptom = ?, updated_at = ?"
            " WHERE work_order_id = ?",
            (symptom, now, work_order_id),
        )
    return {"ok": True, "work_order_id": work_order_id}


def _settings_path_for_todowrite(source_root: Path) -> Path:
    return source_root / ".claude" / "settings.json"


def todowrite_should_emit(source_root: Path) -> bool:
    """Whether to emit a TodoWrite update payload (only inside Claude Code)."""

    return (
        bool(os.environ.get("CLAUDE_CODE")) or _settings_path_for_todowrite(source_root).is_file()
    )
