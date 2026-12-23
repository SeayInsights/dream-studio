"""One governed entry point for external Board edits of existing work orders.

The existing work-order functions still decide which transitions are legal. This
entry point adds project scope, a version check held under a write transaction,
caller attribution, a request record, and a fresh read after commit.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.event_store.studio_db import _connect
from core.projects.queries import _require_db
from core.work_orders.mutations import advance_work_order, block_work_order, unblock_work_order
from core.work_orders.ordering import add_dependency, remove_dependency, set_sequence_order

_ACTIONS = frozenset({"review", "pushed", "block", "unblock", "set_order", "add_dep", "remove_dep"})
_REQUEST_ID = re.compile(r"[A-Za-z0-9-]{1,120}\Z")


def _stored(conn: Any, work_order_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT project_id, status, COALESCE(last_updated_at, updated_at, created_at, '')"
        " AS version, sequence_order, block_reason FROM business_work_orders WHERE work_order_id = ?",
        (work_order_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def board_state(
    *,
    project_id: str,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    """Return the current Board version and fields needed for a governed edit."""
    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        row = _stored(conn, work_order_id)
        pending = _pending_request(conn, work_order_id) if row is not None else None
    if row is None or row["project_id"] != project_id:
        return {"ok": False, "error": "Work order is not in the selected project"}
    return {
        "ok": True,
        "work_order_id": work_order_id,
        **row,
        "pending_request_id": pending["request_id"] if pending else None,
        "pending_action": pending["action"] if pending else None,
        "pending_caller": pending["caller"] if pending else None,
        "pending_value": pending["value"] if pending else None,
    }


def _edge(conn: Any, work_order_id: str, depends_on_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM work_order_dependencies WHERE work_order_id = ? AND depends_on_id = ?",
            (work_order_id, depends_on_id),
        ).fetchone()
        is not None
    )


def _confirm(
    conn: Any,
    work_order_id: str,
    action: str,
    value: str,
    before: dict[str, Any],
    after: dict[str, Any],
) -> bool:
    if before["version"] == after["version"]:
        return False
    if action == "review":
        return after["status"] == "in_review"
    if action == "pushed":
        return after["status"] == "pushed"
    if action == "block":
        return after["status"] == "blocked" and after["block_reason"] == value
    if action == "unblock":
        return after["status"] != "blocked" and after["block_reason"] is None
    if action == "set_order":
        return after["sequence_order"] == int(value)
    if action == "add_dep":
        return _edge(conn, work_order_id, value)
    return not _edge(conn, work_order_id, value)


def _pending_request(conn: Any, work_order_id: str) -> dict[str, str] | None:
    rows = conn.execute(
        "SELECT instance_key, content FROM business_work_order_artifacts"
        " WHERE work_order_id = ? AND kind = 'operator_decision'"
        " AND instance_key LIKE 'board:%'",
        (work_order_id,),
    ).fetchall()
    for row in rows:
        record = json.loads(row["content"])
        if record.get("_board_event") and not record.get("_board_event_sent"):
            return {
                "request_id": str(row["instance_key"]).removeprefix("board:"),
                "action": str(record["action"]),
                "caller": str(record["caller"]),
                "value": str(record.get("value", "")),
            }
    return None


def _deliver_event(db_path: Path, work_order_id: str, instance_key: str) -> dict[str, Any]:
    """Publish a committed Board event; retries reuse its canonical event id."""
    try:
        with _connect(db_path) as conn:
            row = conn.execute(
                "SELECT content FROM business_work_order_artifacts"
                " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = ?",
                (work_order_id, instance_key),
            ).fetchone()
            if row is None:
                raise RuntimeError("Committed Board request marker is missing")
            record = json.loads(row["content"])
        if record.get("_board_event_sent"):
            return {"ok": True}
        event = record.get("_board_event")
        if not isinstance(event, dict) or not event.get("event_id"):
            raise RuntimeError("Committed Board request has no durable event")

        import spool.writer as spool_writer

        spool_writer.write_event(event)
        with _connect(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT content FROM business_work_order_artifacts"
                " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = ?",
                (work_order_id, instance_key),
            ).fetchone()
            if current is None:
                raise RuntimeError("Board request disappeared after event publication")
            saved = json.loads(current["content"])
            if saved.get("_board_event", {}).get("event_id") != event["event_id"]:
                raise RuntimeError("Board request event changed during publication")
            saved["_board_event_sent"] = True
            conn.execute(
                "UPDATE business_work_order_artifacts SET content = ?, updated_at = ?"
                " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = ?",
                (json.dumps(saved), datetime.now(UTC).isoformat(), work_order_id, instance_key),
            )
    except Exception as exc:  # noqa: BLE001 - committed write may need event retry
        return {
            "ok": False,
            "outcome_unknown": True,
            "error": f"Board event publication is pending: {type(exc).__name__}: {exc}",
            "remedy": "Retry the same Board request id to publish its durable event",
        }
    return {"ok": True}


def board_change(
    *,
    project_id: str,
    work_order_id: str,
    action: str,
    expected_status: str,
    expected_updated_at: str,
    request_id: str,
    caller: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
    value: str = "",
) -> dict[str, Any]:
    """Apply a named work-order action or refuse the caller's stale view.

    The request id is an audit/readback marker, not authority for status. A retry
    with the same id republishes a pending event without repeating the state write.
    """
    if action not in _ACTIONS:
        return {"ok": False, "error": f"Unknown Board action: {action}"}
    if not _REQUEST_ID.fullmatch(request_id):
        return {"ok": False, "error": "Board request id must be 1-120 letters, numbers or hyphens"}
    if not caller.strip() or len(caller) > 120:
        return {"ok": False, "error": "Board caller must be named in 1-120 characters"}
    if action == "block" and not value.strip():
        return {"ok": False, "error": "Blocking a work order requires a reason"}
    if action in {"add_dep", "remove_dep"} and not value:
        return {"ok": False, "error": "A dependency target is required"}
    if action == "set_order":
        try:
            int(value)
        except ValueError:
            return {"ok": False, "error": "Sequence order must be an integer"}

    db_path = _require_db(source_root, dream_studio_home)
    instance_key = f"board:{request_id}"
    result: dict[str, Any]
    deferred_events: list[dict[str, Any]] = []
    try:
        with _connect(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute(
                "SELECT content FROM business_work_order_artifacts"
                " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = ?",
                (work_order_id, instance_key),
            ).fetchone()
            if prior is not None:
                previous = json.loads(prior[0])
                if (
                    previous.get("project_id") != project_id
                    or previous.get("caller") != caller
                    or previous.get("action") != action
                    or previous.get("value", "") != value
                ):
                    return {
                        "ok": False,
                        "error": "Board request id was already used for a different change",
                    }
                current = _stored(conn, work_order_id)
                if current is None or current["project_id"] != project_id:
                    return {"ok": False, "error": "Work order is not in the selected project"}
                conn.rollback()
                delivery = _deliver_event(db_path, work_order_id, instance_key)
                if not delivery["ok"]:
                    return delivery
                with _connect(db_path) as read_conn:
                    current = _stored(read_conn, work_order_id)
                if current is None or current["project_id"] != project_id:
                    return {"ok": False, "error": "Work order is not in the selected project"}
                if current["version"] != previous.get("updated_at"):
                    return {
                        "ok": False,
                        "error": "Board request was applied earlier, but the work order changed since; refresh the Board",
                        "stored": current,
                    }
                return {
                    **{k: v for k, v in previous.items() if not k.startswith("_board_")},
                    "already_confirmed": True,
                }

            pending = _pending_request(conn, work_order_id)
            if pending is not None:
                return {
                    "ok": False,
                    "error": "A prior Board event is pending publication; retry that request first",
                    "pending_request_id": pending["request_id"],
                }

            before = _stored(conn, work_order_id)
            if before is None or before["project_id"] != project_id:
                return {"ok": False, "error": "Work order is not in the selected project"}
            if before["status"] != expected_status or before["version"] != expected_updated_at:
                return {
                    "ok": False,
                    "error": "Stale Board view; refresh before changing this work order",
                    "stored": before,
                }
            if before["status"] in {"closed", "cancelled", "deleted"}:
                return {"ok": False, "error": "Terminal work cannot be changed from the Board"}
            if action == "add_dep":
                target = _stored(conn, value)
                if target is None or target["project_id"] != project_id:
                    return {
                        "ok": False,
                        "error": "Dependency target is not in the selected project",
                    }
                cycle = conn.execute(
                    "WITH RECURSIVE chain(id) AS ("
                    " SELECT depends_on_id FROM work_order_dependencies WHERE work_order_id = ?"
                    " UNION SELECT d.depends_on_id FROM work_order_dependencies d JOIN chain c ON d.work_order_id = c.id"
                    ") SELECT 1 FROM chain WHERE id = ? LIMIT 1",
                    (value, work_order_id),
                ).fetchone()
                if cycle is not None:
                    return {"ok": False, "error": "Dependency would create a cycle"}

            common = dict(
                work_order_id=work_order_id,
                source_root=source_root,
                dream_studio_home=dream_studio_home,
                connection=conn,
                actor=caller,
                request_id=request_id,
                strict_event=True,
                deferred_events=deferred_events,
            )
            if action in {"review", "pushed"}:
                changed = advance_work_order(
                    to={"review": "in_review", "pushed": "pushed"}[action],
                    note=value or None,
                    **common,
                )
            elif action == "block":
                changed = block_work_order(reason=value.strip(), **common)
            elif action == "unblock":
                changed = unblock_work_order(**common)
            elif action == "set_order":
                changed = set_sequence_order(sequence_order=int(value), **common)
            elif action == "add_dep":
                changed = add_dependency(depends_on_id=value, **common)
            else:
                changed = remove_dependency(depends_on_id=value, **common)
            if not changed.get("ok") or changed.get("already") or changed.get("already_exists"):
                conn.rollback()
                return {
                    "ok": False,
                    "error": changed.get("error", "Board change did not create a new write"),
                    "domain": changed,
                }

            after = _stored(conn, work_order_id)
            if after is None or not _confirm(
                conn, work_order_id, action, value.strip(), before, after
            ):
                conn.rollback()
                return {
                    "ok": False,
                    "error": "Board change was not confirmed in the work-order read model",
                }
            now = datetime.now(UTC).isoformat()
            result = {
                "ok": True,
                "work_order_id": work_order_id,
                "project_id": project_id,
                "action": action,
                "value": value,
                "request_id": request_id,
                "caller": caller,
                "status": after["status"],
                "updated_at": after["version"],
                "sequence_order": after["sequence_order"],
                "block_reason": after["block_reason"],
            }
            if len(deferred_events) != 1:
                raise RuntimeError("Board writer did not produce exactly one authority event")
            stored_result = {
                **result,
                "_board_event": deferred_events[0],
                "_board_event_sent": False,
            }
            conn.execute(
                "INSERT INTO business_work_order_artifacts"
                " (work_order_id, kind, instance_key, content, created_at, updated_at)"
                " VALUES (?, 'operator_decision', ?, ?, ?, ?)",
                (work_order_id, instance_key, json.dumps(stored_result), now, now),
            )
    except Exception as exc:  # noqa: BLE001 - no success if the transaction or event failed
        return {
            "ok": False,
            "error": f"Board change failed: {type(exc).__name__}: {exc}",
            "outcome_unknown": True,
            "remedy": "Refresh and reconcile this request before retrying",
        }

    delivery = _deliver_event(db_path, work_order_id, instance_key)
    if not delivery["ok"]:
        return {**delivery, "request_id": request_id}

    # A new connection proves the committed authority state, including this request's marker.
    try:
        with _connect(db_path) as conn:
            stored = _stored(conn, work_order_id)
            artifact = conn.execute(
                "SELECT content FROM business_work_order_artifacts"
                " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = ?",
                (work_order_id, instance_key),
            ).fetchone()
            if artifact is None or stored is None or stored["version"] != result["updated_at"]:
                return {
                    "ok": False,
                    "error": "Board change committed but could not be read back; refresh before retrying",
                }
    except Exception as exc:  # noqa: BLE001 - a failed readback is not a confirmed write
        return {"ok": False, "error": f"Board readback failed: {type(exc).__name__}: {exc}"}
    return result
