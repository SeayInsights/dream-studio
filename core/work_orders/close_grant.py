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

A grant can also come from an ASK (``ds work-order ask-operator --act grant-close``): the agent
raises the ask in the chat, the operator confirms it at a terminal, and ``answer_grant_ask`` makes
the same grant and spends the ask in ONE transaction, so a failure leaves the ask unanswered and
answerable again, never answered with nothing granted. The grant records the ask and the label of
how it was confirmed (``terminal``, or ``harness-prompt``: the operator's pick in Claude Code's
question prompt, see ``harness_prompt``).

A grant EXPIRES (``GRANT_TTL_HOURS``): the expiry is recorded on it and ``consume`` refuses it
afterwards, so a permission the operator gave in passing does not wait for an agent for ever. A
grant recorded before expiry existed carries no expiry and is refused the same way; the operator
grants again.

Either way the close event records the reason kind and which of the two authorised it.

THE LIMIT, same as the owner challenge: a program running as the same user can supply a terminal
or write the row. This stops an agent that skips the instruction; it is not a security boundary.
There is deliberately no flag on ``close`` that carries a grant: the close looks the grant up in
the authority, so an agent has nothing to pass.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.work_orders import owner_challenge
from core.work_orders.owner_challenge import CLOSE_REASON_KINDS, LIMIT_NOTE, SOURCES

_KEY = "close_grant:"
_MIN_REASON_CHARS = 20
GRANT_TTL_HOURS = 24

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


def _validated(
    reason_kind: str, reason: str, granted_by: str, via: str, sources: tuple[str, ...] = SOURCES
) -> tuple[str, dict[str, Any] | None]:
    """The operator's words, whitespace-normalised, or the refusal to return."""
    if via not in sources:
        return "", {"ok": False, "error": f"a confirmation source is one of {sources}, not {via!r}"}
    if reason_kind not in CLOSE_REASON_KINDS:
        return "", {
            "ok": False,
            "error": f"reason kind must be one of {CLOSE_REASON_KINDS}, not {reason_kind!r}",
        }
    words = " ".join((reason or "").split())
    if len(words) < _MIN_REASON_CHARS:
        return "", {
            "ok": False,
            "error": f"the grant needs the operator's words, {_MIN_REASON_CHARS}+ characters",
        }
    if not granted_by:
        return "", {"ok": False, "error": "a grant records who gave it"}
    return words, None


def _insert_grant(
    conn: Any,
    work_order_id: str,
    reason_kind: str,
    words: str,
    *,
    granted_by: str,
    via: str,
    ask_id: str | None,
    moment: datetime,
) -> dict[str, Any]:
    """Write the grant row on ``conn``, in whatever transaction the caller holds."""
    if (
        conn.execute(
            "SELECT 1 FROM business_work_orders WHERE work_order_id = ?", (work_order_id,)
        ).fetchone()
        is None
    ):
        raise LookupError(f"Work order not found: {work_order_id}")
    record = {
        "kind": "close_grant",
        "grant_id": secrets.token_hex(8),
        "work_order_id": work_order_id,
        "reason_kind": reason_kind,
        "reason": words,
        "granted_by": granted_by,
        "granted_via": via,
        "granted_at": moment.isoformat(),
        "expires_at": (moment + timedelta(hours=GRANT_TTL_HOURS)).isoformat(),
        "state": "granted",
        **({"ask_id": ask_id} if ask_id else {}),
    }
    conn.execute(
        "INSERT INTO business_work_order_artifacts"
        " (work_order_id, kind, instance_key, content, created_at, updated_at)"
        " VALUES (?, 'operator_decision', ?, ?, ?, ?)",
        (
            work_order_id,
            _KEY + record["grant_id"],
            json.dumps(record),
            record["granted_at"],
            record["granted_at"],
        ),
    )
    return record


def grant(
    work_order_id: str,
    reason_kind: str,
    reason: str,
    *,
    db_path: Path,
    granted_by: str,
    via: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record the operator's grant. ``granted_by`` is the terminal's user, after confirming.

    ``via`` is the LABEL the caller gives for how the operator confirmed; it is not proof, since
    any code that can call this can state it. A direct grant is the terminal command's and takes
    no other source: a harness prompt confirms an ASK, through ``answer_grant_ask``.
    """
    try:
        words, refused = _validated(reason_kind, reason, granted_by, via, ("terminal",))
        if refused:
            return refused
        with _connect(db_path) as conn:
            record = _insert_grant(
                conn,
                work_order_id,
                reason_kind,
                words,
                granted_by=granted_by,
                via=via,
                ask_id=None,
                moment=now or datetime.now(UTC),
            )
    except LookupError as exc:
        return {"ok": False, "error": str(exc.args[0])}
    except Exception as exc:  # noqa: BLE001 - a grant that cannot be written is a refusal
        return {"ok": False, "error": f"grant not written: {type(exc).__name__}: {exc}"}
    return {"ok": True, "grant": record, "text": describe(record), "limit": LIMIT_NOTE}


def answer_grant_ask(
    work_order_id: str,
    ask_id: str,
    *,
    db_path: Path,
    answered_by: str,
    nonce: str,
    via: str,
    evidence: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The operator's confirmation of a ``grant_close`` ask: spend the ask and make the grant.

    One transaction (``owner_challenge.answer`` with the grant written inside it): the ask is
    marked used and the grant row inserted together, or neither. A failure while writing the grant
    leaves the ask ``issued`` and unexpired, so the operator can confirm it again; a replay finds
    the ask used and grants nothing. The grant carries the ask's own kind and words.
    """
    made: dict[str, Any] = {}

    def write_grant(conn: Any, ask: dict[str, Any], moment: datetime) -> None:
        words, refused = _validated(ask["reason_kind"], ask["reason"], answered_by, via)
        if refused:
            raise ValueError(refused["error"])
        made.update(
            _insert_grant(
                conn,
                work_order_id,
                ask["reason_kind"],
                words,
                granted_by=answered_by,
                via=via,
                ask_id=ask_id,
                moment=moment,
            )
        )

    result = owner_challenge.answer(
        work_order_id,
        ask_id,
        db_path=db_path,
        answered_by=answered_by,
        nonce=nonce,
        via=via,
        on_answered=write_grant,
        evidence=evidence,
        now=now,
    )
    if not result["ok"]:
        return result
    return {"ok": True, "grant": made, "text": describe(made), "limit": LIMIT_NOTE}


def _ask_row(conn: Any, work_order_id: str, ask_id: Any) -> str | None:
    row = conn.execute(
        "SELECT content FROM business_work_order_artifacts"
        " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = ?",
        (work_order_id, "challenge:" + str(ask_id)),
    ).fetchone()
    return row[0] if row else None


def _ask_transcript_refusal(ask_raw: str | None) -> str | None:
    """Why the harness' transcript does not bear out the ask a ``harness-prompt`` grant came from."""
    if ask_raw is None:
        return "the grant names an ask that is not on this work order, so it cannot be checked"
    return owner_challenge.transcript_refusal(json.loads(ask_raw))


def _transcripts_checked(
    db_path: Path, work_order_id: str, reason_kind: str, when: datetime
) -> dict[str, tuple[str, str | None, str | None]]:
    """For each live ``harness-prompt`` grant: its row, its ask's row and why the ask is unproved.

    Run BEFORE the write lock is taken: a transcript can be tens of MB, and the lock would stall
    every other writer for the read. ``consume`` compares both rows byte for byte under the lock.
    """
    checked: dict[str, tuple[str, str | None, str | None]] = {}
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT instance_key, content FROM business_work_order_artifacts"
            " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key LIKE ?",
            (work_order_id, _KEY + "%"),
        ).fetchall()
        for key, raw in rows:
            record = json.loads(raw)
            stamp = record.get("expires_at")
            if (
                record.get("state") == "granted"
                and record.get("reason_kind") == reason_kind
                and record.get("granted_via") == "harness-prompt"
                and stamp
                and when < datetime.fromisoformat(stamp)
            ):
                checked[key] = (raw, _ask_row(conn, work_order_id, record.get("ask_id")), None)
    return {
        key: (raw, ask_raw, _ask_transcript_refusal(ask_raw))
        for key, (raw, ask_raw, _) in checked.items()
    }


def consume(
    work_order_id: str,
    reason_kind: str,
    *,
    db_path: Path,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Spend an unused, unexpired grant for exactly this work order and reason kind, once.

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
        when = now or datetime.now(UTC)
        moment = when.isoformat()
        expired = 0
        unproved: list[str] = []
        proved = _transcripts_checked(db_path, work_order_id, reason_kind, when)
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
                stamp = record.get("expires_at")
                if not stamp or when >= datetime.fromisoformat(stamp):
                    expired += 1
                    continue
                if record.get("granted_via") == "harness-prompt":
                    seen = proved.get(key)
                    if seen is None or seen[:2] != (
                        raw,
                        _ask_row(conn, work_order_id, record.get("ask_id")),
                    ):
                        why = "the grant or its ask changed while it was checked; retry"
                    else:
                        why = seen[2]
                    if why:
                        unproved.append(why)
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
                        "granted_via": record.get("granted_via"),
                        "reason": record.get("reason"),
                    }
    except Exception as exc:  # noqa: BLE001 - unreadable or unwritable is a refusal
        return {"ok": False, "error": f"grants unreadable: {type(exc).__name__}: {exc}"}
    if unproved:
        return {"ok": False, "error": unproved[0]}
    if expired:
        return {
            "ok": False,
            "error": (
                f"the operator's grant of a {reason_kind!r} close of this work order has expired"
                f" (grants last {GRANT_TTL_HOURS} hours); the operator grants again with"
                f" `{GRANT_COMMAND}`"
            ),
        }
    return none
