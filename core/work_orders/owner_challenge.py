"""An owner-answered challenge for the three acts that certify without a review.

THE GAP (work order 3a7c0f5d). ``ds work-order close --force`` skips gates and
``ds work-order attest`` records a passing verdict, and ``ds work-order close --message`` closes in
"the operator's words". None asked who was acting; the rule that
the owner must say yes, naming what is skipped, lived only as instruction text in CLAUDE.md
and AGENTS.md, so an agent that skipped the instruction faced nothing.

THE MECHANISM. Three steps, three commands:

1. ``challenge`` writes a record naming the work order and the act: the exact gates to be
   skipped (force), the exact reason (attest), or the reason kind and the words (message_close:
   the operator's SIGN-OFF on why the work order is being closed without a gate), a random nonce,
   and an expiry of at most ``MAX_TTL_MINUTES``.
2. ``answer`` -- run by the owner from a real terminal -- prints that text and asks for
   confirmation. Only a typed confirmation marks the record answered.
3. The act passes the challenge id. ``consume`` accepts it only when the record is answered,
   unexpired, unused and matches the work order and the gate list or reason EXACTLY, and
   marks it used with a compare-and-swap in the same transaction, BEFORE the act runs. A
   mismatch, an expired answer or a second use is refused with the reason, and the act's own
   record names the answer.

A challenge that cannot be written or read is a refusal, never a pass.

THE LIMIT, stated here and in the command output: a program running as the same user can supply
a terminal. This stops an agent that skips the instruction. It is not a security boundary.

The records live in ``business_work_order_artifacts`` (kind ``operator_decision``, instance key
``challenge:<id>``), the same store the Board's request markers use, so no migration is needed
and the compare-and-swap is one UPDATE.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

MAX_TTL_MINUTES = 15
ACTS = ("force", "attest", "message_close")
#: Why a work order may be closed in words instead of by its gates. Nothing else is a reason: a
#: work order whose work is done and unverified is closed by a launched verifier, not by words.
CLOSE_REASON_KINDS = ("duplicate", "already-concluded", "superseded-by-operator-decision")
_KEY = "challenge:"
_MIN_REASON_CHARS = 20

LIMIT_NOTE = (
    "Limit: a program running as the same user can supply a terminal. This stops an agent"
    " that skips the instruction; it is not a security boundary."
)


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def normalise_gates(gates: Any) -> list[str]:
    """The sorted, de-duplicated gate names; a gate is the text before the first colon."""
    names = {str(g).split(":")[0].strip() for g in (gates or []) if str(g).strip()}
    return sorted(n for n in names if n)


def _subject(
    act: str, gates: Any, reason: str | None, reason_kind: str | None = None
) -> dict[str, Any]:
    if act == "force":
        names = normalise_gates(gates)
        if not names:
            raise ValueError("a force challenge must name the gates to be skipped")
        return {"gates": names}
    if act == "attest":
        text = " ".join((reason or "").split())
        if len(text) < _MIN_REASON_CHARS:
            raise ValueError(
                f"an attest challenge needs a reason of {_MIN_REASON_CHARS}+ characters"
            )
        return {"reason": text}
    if act == "message_close":
        text = " ".join((reason or "").split())
        if reason_kind not in CLOSE_REASON_KINDS:
            raise ValueError(
                f"a message-close challenge needs a reason kind of {CLOSE_REASON_KINDS}"
            )
        if len(text) < _MIN_REASON_CHARS:
            raise ValueError(
                f"a message-close challenge needs the message, {_MIN_REASON_CHARS}+ characters"
            )
        return {"reason_kind": reason_kind, "reason": text}
    raise ValueError(f"act must be one of {ACTS}")


def describe(record: dict[str, Any]) -> str:
    """The text the owner reads before confirming."""
    if record["act"] == "force":
        what = "FORCE-CLOSE, skipping these gates: " + ", ".join(record["gates"])
    elif record["act"] == "message_close":
        what = f"CLOSE WITHOUT GATES ({record['reason_kind']}), in these words: {record['reason']}"
    else:
        what = f"ATTEST complete, with this reason: {record['reason']}"
    return (
        f"Work order {record['work_order_id']}\n"
        f"  {what}\n"
        f"  challenge {record['challenge_id']}, expires {record['expires_at']}"
    )


def _connect(db_path: Path):
    from core.event_store.studio_db import _connect as connect

    return connect(db_path)


def _read(conn: Any, work_order_id: str, challenge_id: str) -> tuple[str, dict[str, Any]] | None:
    row = conn.execute(
        "SELECT content FROM business_work_order_artifacts"
        " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = ?",
        (work_order_id, _KEY + challenge_id),
    ).fetchone()
    if row is None:
        return None
    raw = row[0]
    return raw, json.loads(raw)


def issue(
    work_order_id: str,
    act: str,
    *,
    db_path: Path,
    gates: Any = None,
    reason: str | None = None,
    reason_kind: str | None = None,
    ttl_minutes: int = MAX_TTL_MINUTES,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write a challenge. Refuses (never raises) on anything it cannot record."""
    try:
        subject = _subject(act, gates, reason, reason_kind)
        ttl = max(1, min(int(ttl_minutes), MAX_TTL_MINUTES))
        issued = _now(now)
        record = {
            "kind": "owner_challenge",
            "challenge_id": secrets.token_hex(8),
            "nonce": secrets.token_hex(16),
            "act": act,
            "work_order_id": work_order_id,
            **subject,
            "issued_at": issued.isoformat(),
            "expires_at": (issued + timedelta(minutes=ttl)).isoformat(),
            "state": "issued",
        }
        with _connect(db_path) as conn:
            exists = conn.execute(
                "SELECT 1 FROM business_work_orders WHERE work_order_id = ?", (work_order_id,)
            ).fetchone()
            if exists is None:
                return {"ok": False, "error": f"Work order not found: {work_order_id}"}
            conn.execute(
                "INSERT INTO business_work_order_artifacts"
                " (work_order_id, kind, instance_key, content, created_at, updated_at)"
                " VALUES (?, 'operator_decision', ?, ?, ?, ?)",
                (
                    work_order_id,
                    _KEY + record["challenge_id"],
                    json.dumps(record),
                    record["issued_at"],
                    record["issued_at"],
                ),
            )
    except Exception as exc:  # noqa: BLE001 - a challenge that cannot be written is a refusal
        return {"ok": False, "error": f"challenge not written: {type(exc).__name__}: {exc}"}
    return {"ok": True, "challenge": record, "text": describe(record), "limit": LIMIT_NOTE}


def show(work_order_id: str, challenge_id: str, *, db_path: Path) -> dict[str, Any]:
    try:
        with _connect(db_path) as conn:
            found = _read(conn, work_order_id, challenge_id)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"challenge unreadable: {type(exc).__name__}: {exc}"}
    if found is None:
        return {"ok": False, "error": f"no challenge {challenge_id} on work order {work_order_id}"}
    return {"ok": True, "challenge": found[1], "text": describe(found[1])}


def answer(
    work_order_id: str,
    challenge_id: str,
    *,
    db_path: Path,
    answered_by: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Mark an issued, unexpired challenge answered. The CALLER has confirmed at a terminal."""
    try:
        moment = _now(now)
        with _connect(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            found = _read(conn, work_order_id, challenge_id)
            if found is None:
                return {"ok": False, "error": f"no challenge {challenge_id}"}
            raw, record = found
            if record.get("state") != "issued":
                return {"ok": False, "error": f"challenge is {record.get('state')}, not issued"}
            if moment >= datetime.fromisoformat(record["expires_at"]):
                return {"ok": False, "error": "challenge has expired; issue a new one"}
            record.update(state="answered", answered_by=answered_by, answered_at=moment.isoformat())
            landed = conn.execute(
                "UPDATE business_work_order_artifacts SET content = ?, updated_at = ?"
                " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = ?"
                " AND content = ?",
                (json.dumps(record), moment.isoformat(), work_order_id, _KEY + challenge_id, raw),
            ).rowcount
            if landed != 1:
                return {"ok": False, "error": "challenge changed while answering; retry"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"challenge not answered: {type(exc).__name__}: {exc}"}
    return {"ok": True, "challenge": record}


def consume(
    challenge_id: str | None,
    *,
    work_order_id: str,
    act: str,
    db_path: Path,
    gates: Any = None,
    reason: str | None = None,
    reason_kind: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Accept an answer for exactly this act, once. ``{"ok": False, "error": ...}`` otherwise.

    Every refusal is a return value; an exception while reading or writing is also a refusal.
    The compare-and-swap marks the record used before the caller acts.
    """
    if not challenge_id:
        return {"ok": False, "error": "no owner answer supplied"}
    try:
        subject = _subject(act, gates, reason, reason_kind)
        moment = _now(now)
        with _connect(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            found = _read(conn, work_order_id, challenge_id)
            if found is None:
                return {"ok": False, "error": f"no challenge {challenge_id} on this work order"}
            raw, record = found
            if record.get("act") != act or record.get("work_order_id") != work_order_id:
                return {"ok": False, "error": "the answer is for a different act or work order"}
            state = record.get("state")
            if state == "used":
                return {"ok": False, "error": "the answer was already used (one act per answer)"}
            if state != "answered":
                return {
                    "ok": False,
                    "error": "the challenge has not been answered by the owner at a terminal",
                }
            issued = datetime.fromisoformat(record["issued_at"])
            expires = datetime.fromisoformat(record["expires_at"])
            if expires - issued > timedelta(minutes=MAX_TTL_MINUTES) or moment >= expires:
                return {"ok": False, "error": "the answer has expired; issue a new challenge"}
            for key, wanted in subject.items():
                if record.get(key) != wanted:
                    return {
                        "ok": False,
                        "error": f"the answer was for {key} {record.get(key)!r}, but this act"
                        f" is for {wanted!r}",
                    }
            record.update(state="used", used_at=moment.isoformat())
            landed = conn.execute(
                "UPDATE business_work_order_artifacts SET content = ?, updated_at = ?"
                " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = ?"
                " AND content = ?",
                (json.dumps(record), moment.isoformat(), work_order_id, _KEY + challenge_id, raw),
            ).rowcount
            if landed != 1:
                return {"ok": False, "error": "the answer was used by another act"}
    except Exception as exc:  # noqa: BLE001 - unreadable or unwritable is a refusal, never a pass
        return {"ok": False, "error": f"challenge unreadable: {type(exc).__name__}: {exc}"}
    return {"ok": True, "answer": challenge_id, "answered_by": record.get("answered_by")}
