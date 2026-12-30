"""The operator's standing permission to close one work order in words, for one reason kind.

``ds work-order close <id> --message ...`` closes with no gate: no check, no review, no
verifier. That is the one door an agent could walk through to dodge the rule that tests are run
by a different agent than the one that wrote them, so it is shut by default. It opens for a work
order only when the operator has said so for THAT work order and THAT reason kind, in one of two
ways:

- a GRANT (this module): ``ds work-order grant-close <id> --reason-kind <kind> --reason "..."``,
  which the operator runs from a real terminal and which asks them to type the work order id.
  The grant is recorded with who gave it and the operator's own words, and is used once.
- a SIGN-OFF (``owner_challenge``, act ``message_close``): the agent writes a challenge naming the
  kind and the exact message, the operator answers it at a terminal, and the close passes the
  answer.

Either way the close event records the reason kind and which of the two authorised it.

THE LIMIT, same as the owner challenge: a program running as the same user can supply a terminal
or write the row. This stops an agent that skips the instruction; it is not a security boundary.
There is deliberately no flag on ``close`` that carries a grant: the close looks the grant up in
the authority, so an agent has nothing to pass.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.work_orders.owner_challenge import CLOSE_REASON_KINDS, LIMIT_NOTE

_KEY = "close_grant:"
_MIN_REASON_CHARS = 20

GRANT_COMMAND = (
    'ds work-order grant-close <work_order_id> --reason-kind <kind> --reason "<operator words>"'
)


def _connect(db_path: Path):
    from core.event_store.studio_db import _connect as connect

    return connect(db_path)


def describe(record: dict[str, Any]) -> str:
    """The text the operator reads before confirming."""
    return (
        f"Work order {record['work_order_id']}\n"
        f"  PERMIT one close without gates, reason kind: {record['reason_kind']}\n"
        f"  in the operator's words: {record['reason']}"
    )


def grant(
    work_order_id: str,
    reason_kind: str,
    reason: str,
    *,
    db_path: Path,
    granted_by: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record the operator's grant. ``granted_by`` is the terminal's user, after confirming."""
    try:
        if reason_kind not in CLOSE_REASON_KINDS:
            return {
                "ok": False,
                "error": f"reason kind must be one of {CLOSE_REASON_KINDS}, not {reason_kind!r}",
            }
        words = " ".join((reason or "").split())
        if len(words) < _MIN_REASON_CHARS:
            return {
                "ok": False,
                "error": f"the grant needs the operator's words, {_MIN_REASON_CHARS}+ characters",
            }
        if not granted_by:
            return {"ok": False, "error": "a grant records who gave it"}
        moment = (now or datetime.now(UTC)).isoformat()
        record = {
            "kind": "close_grant",
            "grant_id": secrets.token_hex(8),
            "work_order_id": work_order_id,
            "reason_kind": reason_kind,
            "reason": words,
            "granted_by": granted_by,
            "granted_at": moment,
            "state": "granted",
        }
        with _connect(db_path) as conn:
            if (
                conn.execute(
                    "SELECT 1 FROM business_work_orders WHERE work_order_id = ?",
                    (work_order_id,),
                ).fetchone()
                is None
            ):
                return {"ok": False, "error": f"Work order not found: {work_order_id}"}
            conn.execute(
                "INSERT INTO business_work_order_artifacts"
                " (work_order_id, kind, instance_key, content, created_at, updated_at)"
                " VALUES (?, 'operator_decision', ?, ?, ?, ?)",
                (work_order_id, _KEY + record["grant_id"], json.dumps(record), moment, moment),
            )
    except Exception as exc:  # noqa: BLE001 - a grant that cannot be written is a refusal
        return {"ok": False, "error": f"grant not written: {type(exc).__name__}: {exc}"}
    return {"ok": True, "grant": record, "text": describe(record), "limit": LIMIT_NOTE}


def consume(
    work_order_id: str,
    reason_kind: str,
    *,
    db_path: Path,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Spend an unused grant for exactly this work order and reason kind, once.

    Every refusal is a return value, and it names the command the operator runs.
    """
    none = {
        "ok": False,
        "error": (
            f"the operator has not granted a {reason_kind!r} close of this work order; the"
            f" operator runs `{GRANT_COMMAND}`, or signs off this exact message with"
            " `ds work-order challenge <id> --message-close ...` and"
            " `ds work-order challenge-answer`"
        ),
    }
    try:
        moment = (now or datetime.now(UTC)).isoformat()
        with _connect(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT instance_key, content FROM business_work_order_artifacts"
                " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key LIKE ?"
                " ORDER BY created_at, instance_key",
                (work_order_id, _KEY + "%"),
            ).fetchall()
            for key, raw in rows:
                record = json.loads(raw)
                if record.get("state") != "granted" or record.get("reason_kind") != reason_kind:
                    continue
                record.update(state="used", used_at=moment)
                landed = conn.execute(
                    "UPDATE business_work_order_artifacts SET content = ?, updated_at = ?"
                    " WHERE work_order_id = ? AND kind = 'operator_decision'"
                    " AND instance_key = ? AND content = ?",
                    (json.dumps(record), moment, work_order_id, key, raw),
                ).rowcount
                if landed == 1:
                    return {
                        "ok": True,
                        "grant_id": record["grant_id"],
                        "granted_by": record.get("granted_by"),
                        "reason": record.get("reason"),
                    }
    except Exception as exc:  # noqa: BLE001 - unreadable or unwritable is a refusal
        return {"ok": False, "error": f"grants unreadable: {type(exc).__name__}: {exc}"}
    return none
