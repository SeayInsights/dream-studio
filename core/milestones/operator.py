"""Operator doors for a milestone that the gate path cannot finish.

The words are the operator's. An agent must not invent them. Closing this way
does not mark work orders done. Deleting marks the milestone deleted and deletes
the work orders under it the same way, without marking their tasks done.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.event_store.studio_db import _connect
from core.milestones.close import _require_db
from core.milestones.status import MILESTONE_ABANDONED_STATUSES, MILESTONE_COMPLETE


def _words(text: str | None, *, missing: str) -> str | dict[str, Any]:
    message = (text or "").strip()
    if not message:
        return {"ok": False, "error": missing}
    return message


def _emit(
    event_type: str, payload: dict[str, Any], *, project_id: str, milestone_id: str
) -> str | None:
    try:
        import spool.writer as spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        spool_writer.write_event(
            CanonicalEventEnvelope(
                event_type=event_type,
                session_id=None,
                payload=payload,
                timestamp=payload["recorded_at"],
                severity="info",
                trace={
                    "domain": "sdlc",
                    "project_id": project_id,
                    "milestone_id": milestone_id,
                    "attribution_status": "fully_attributed",
                },
            ).to_dict()
        )
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    return None


def close_on_operator_message(
    *,
    milestone_id: str,
    operator_message: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    """Close from any non-terminal status. Open work orders stay as they are."""
    words = _words(
        operator_message,
        missing="Closing a milestone needs the operator's own message.",
    )
    if isinstance(words, dict):
        return words

    db_path = _require_db(source_root, dream_studio_home)
    now = datetime.now(UTC).isoformat()
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT project_id, title, status FROM business_milestones WHERE milestone_id = ?",
            (milestone_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": f"Milestone not found: {milestone_id}"}
        project_id, title, current = row
        if current == MILESTONE_COMPLETE or current in MILESTONE_ABANDONED_STATUSES:
            return {
                "ok": False,
                "error": f"Milestone {milestone_id} is already {current}.",
                "status": current,
            }
        open_count = conn.execute(
            "SELECT COUNT(*) FROM business_work_orders"
            " WHERE milestone_id = ? AND status NOT IN ('closed', 'cancelled', 'deleted')",
            (milestone_id,),
        ).fetchone()[0]
        updated = conn.execute(
            "UPDATE business_milestones SET status = ?, updated_at = ?"
            " WHERE milestone_id = ? AND status = ?",
            (MILESTONE_COMPLETE, now, milestone_id, current),
        ).rowcount
        conn.commit()
    if updated != 1:
        return {"ok": False, "error": f"Milestone {milestone_id} changed while it was closing."}

    payload = {
        "milestone_id": milestone_id,
        "title": title,
        "project_id": project_id,
        "forced": False,
        "operator_message": words,
        "from_status": current,
        "recorded_at": now,
    }
    event_error = _emit(
        "milestone.completed", payload, project_id=project_id, milestone_id=milestone_id
    )
    result = {
        "ok": event_error is None,
        "milestone_id": milestone_id,
        "title": title,
        "project_id": project_id,
        "status": MILESTONE_COMPLETE,
        "forced": False,
        "operator_message": words,
        "from_status": current,
        "work_orders_left_open": open_count,
        "graders_convened": False,
    }
    if event_error is not None:
        result["event_write_error"] = event_error
    return result


def delete_milestone(
    *,
    milestone_id: str,
    reason: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    """Delete a milestone and the work orders under it. Tasks are not marked done."""
    words = _words(reason, missing="Deleting a milestone needs the operator's reason.")
    if isinstance(words, dict):
        return words

    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT project_id, title, status FROM business_milestones WHERE milestone_id = ?",
            (milestone_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": f"Milestone not found: {milestone_id}"}
        project_id, title, current = row
        if current in MILESTONE_ABANDONED_STATUSES:
            return {
                "ok": False,
                "error": f"Milestone {milestone_id} is already deleted.",
                "status": current,
            }
        work_order_ids = [
            item[0]
            for item in conn.execute(
                "SELECT work_order_id FROM business_work_orders"
                " WHERE milestone_id = ? AND status != 'deleted'",
                (milestone_id,),
            ).fetchall()
        ]

    from core.work_orders.mutations import delete_work_order

    deleted_orders: list[str] = []
    for work_order_id in work_order_ids:
        outcome = delete_work_order(
            work_order_id=work_order_id,
            reason=words,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
        if not outcome.get("ok"):
            return {
                "ok": False,
                "error": outcome.get("error") or f"Could not delete work order {work_order_id}.",
                "milestone_id": milestone_id,
                "work_orders_deleted": deleted_orders,
            }
        deleted_orders.append(work_order_id)

    now = datetime.now(UTC).isoformat()
    with _connect(db_path) as conn:
        updated = conn.execute(
            "UPDATE business_milestones SET status = 'deleted', updated_at = ?"
            " WHERE milestone_id = ? AND status = ?",
            (now, milestone_id, current),
        ).rowcount
        conn.commit()
    if updated != 1:
        return {"ok": False, "error": f"Milestone {milestone_id} changed while it was deleting."}

    payload = {
        "milestone_id": milestone_id,
        "project_id": project_id,
        "title": title,
        "reason": words,
        "from_status": current,
        "deletion_context": "operator",
        "recorded_at": now,
    }
    event_error = _emit(
        "milestone.deleted", payload, project_id=project_id, milestone_id=milestone_id
    )
    result = {
        "ok": event_error is None,
        "milestone_id": milestone_id,
        "title": title,
        "project_id": project_id,
        "status": "deleted",
        "reason": words,
        "from_status": current,
        "work_orders_deleted": deleted_orders,
    }
    if event_error is not None:
        result["event_write_error"] = event_error
    return result
