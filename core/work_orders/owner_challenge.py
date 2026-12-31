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

AN ASK is a challenge raised from a chat (``ds work-order ask-operator``, work order 510a1093):
the same record, plus the one act ``grant_close``, where the operator's confirmation records a
close grant instead of marking a message signed off. The record names the source of the
confirmation (``answered_via``) and the act's own record repeats it. The sources are
``terminal`` (a typed confirmation at a real terminal) and ``harness-prompt`` (the operator's pick in
Claude Code's own question prompt, recorded from a hook payload: ``harness_prompt``).
``answered_via`` is a recorded LABEL, not proof: any code that can call ``answer`` (or write the
row) can say ``terminal``, and a program that pipes a payload into ``record-prompt-answer`` can
say ``harness-prompt``.

A confirmation that arrives through the chat itself is NOT a source: a line in the chat is text
the agent can write, and nothing here accepts it. The harness carrier is different, because the
harness writes it: the ``AskUserQuestion`` ``PostToolUse`` payload carries the operator's selected
option, and Claude Code's own transcript records whether a person made the permission decision
(``source: user_temporary``) or a hook did (``source: hook``), measured. A payload alone is text a
same-user shell can write, so ``harness_prompt.record`` stores only the label and the claimed
session and tool call, and ``consume`` (and the close-grant consume) re-checks the transcript,
found from the config root and the session id, and refuses without a person-answered result for
this ask's exact question. See ``harness_prompt`` for what that proves and does not.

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
from typing import Any, Callable

MAX_TTL_MINUTES = 15
ACTS = ("force", "attest", "message_close", "grant_close")
#: How the operator's confirmation reached the record. See "AN ASK" above.
SOURCES = ("terminal", "harness-prompt")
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
    if act in ("message_close", "grant_close"):
        text = " ".join((reason or "").split())
        label = act.replace("_", "-")
        if reason_kind not in CLOSE_REASON_KINDS:
            raise ValueError(f"a {label} challenge needs a reason kind of {CLOSE_REASON_KINDS}")
        if len(text) < _MIN_REASON_CHARS:
            raise ValueError(
                f"a {label} challenge needs the words, {_MIN_REASON_CHARS}+ characters"
            )
        return {"reason_kind": reason_kind, "reason": text}
    raise ValueError(f"act must be one of {ACTS}")


def describe(record: dict[str, Any]) -> str:
    """The text the owner reads before confirming."""
    if record["act"] == "force":
        what = "FORCE-CLOSE, skipping these gates: " + ", ".join(record["gates"])
    elif record["act"] == "message_close":
        what = f"CLOSE WITHOUT GATES ({record['reason_kind']}), in these words: {record['reason']}"
    elif record["act"] == "grant_close":
        what = (
            f"PERMIT one close without gates ({record['reason_kind']}), in the operator's words:"
            f" {record['reason']}"
        )
    else:
        what = f"ATTEST complete, with this reason: {record['reason']}"
    return (
        f"Work order {record['work_order_id']}\n"
        f"  {what}\n"
        f"  challenge {record['challenge_id']}, nonce {record['nonce']},"
        f" expires {record['expires_at']}"
    )


#: The command-line spelling of each act an ask can be for.
ASK_ACTS = {"grant-close": "grant_close", "force-close": "force", "message-close": "message_close"}


def ask_text(record: dict[str, Any], *, home: Path | None = None) -> str:
    """What the agent says to the operator, word for word, and the one thing they confirm.

    The operator is shown the exact act, work order, kind and words, then told the single command
    to run at a terminal. It says plainly that a reply in the chat confirms nothing, so an agent
    that relays this has not told the operator something untrue about what a "yes" does.
    """
    home_flag = f" --home {home}" if home else ""
    return (
        "I need you to confirm ONE thing, and a reply in this chat does not confirm it.\n"
        f"{describe(record)}\n"
        "To confirm, run this yourself in a terminal (it asks you to type the challenge id):\n"
        f"  ds{home_flag} work-order challenge-answer {record['work_order_id']}"
        f" {record['challenge_id']}\n"
        "If you do not run it before the expiry, nothing happens and I will not close this."
    )


#: What a harness-prompt answer must carry. ``consume`` looks these up in the harness' transcript.
EVIDENCE_KEYS = ("session_id", "tool_use_id", "question", "selected")


def _is_evidence(evidence: Any) -> bool:
    return isinstance(evidence, dict) and all(
        isinstance(evidence.get(k), str) and 0 < len(evidence[k]) <= 2000 for k in EVIDENCE_KEYS
    )


def transcript_refusal(record: dict[str, Any]) -> str | None:
    """For an ask answered through the harness prompt, why the transcript does not bear it out.

    A ``harness-prompt`` answer is a label until the harness' own transcript shows a person made
    the permission decision (``harness_prompt.transcript_problem``); ``None`` for any other source.
    The transcript is looked for under the config root the ask was raised under, not under the
    spending process's own (``harness_prompt.pinned_root``).
    """
    if record.get("answered_via") != "harness-prompt":
        return None
    from core.work_orders import harness_prompt

    return harness_prompt.transcript_problem(record, record.get("answered_evidence"))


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
    config_root: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write a challenge. Refuses (never raises) on anything it cannot record.

    An ask passes ``config_root``, the Claude Code config root of the process raising it; it is
    written into the record so the transcript of a harness-prompt confirmation is read from there
    and not from wherever the spending process points (``harness_prompt.pinned_root``).
    """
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
            **(
                {"config_root": str(Path(config_root).absolute())}
                if config_root is not None
                else {}
            ),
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
    nonce: str,
    via: str,
    on_answered: Callable[[Any, dict[str, Any], datetime], None] | None = None,
    evidence: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Mark an issued, unexpired challenge answered. The CALLER has confirmed at a terminal.

    ``nonce`` is the nonce of the record whose text the operator was shown; an answer for any
    other record (reissued, replaced) does not land. It binds the answer to that record; it is
    not a secret (the ask text prints it) and it adds nothing against a caller that can read the
    ask. ``via`` is a LABEL the caller states, checked only against ``SOURCES``; it is not proof of
    how the operator confirmed, because any code that can call this function can say "terminal".

    A ``grant_close`` ask is answered only together with the grant it asks for: ``on_answered``
    runs inside the same transaction, after the ask is marked used, and a failure in it rolls the
    ask back to ``issued``, so a confirmation is never left answered with nothing granted. Any
    other act is left ``answered`` for the act to consume.

    ``evidence`` is what the carrier saw (the session and tool call of a harness prompt, the
    settings files checked) and is stored on the record; a ``harness-prompt`` answer without it
    is refused, so the label cannot be stated bare.
    """
    if via not in SOURCES:
        return {"ok": False, "error": f"a confirmation source is one of {SOURCES}, not {via!r}"}
    if via == "harness-prompt" and not _is_evidence(evidence):
        return {
            "ok": False,
            "error": "a harness-prompt answer carries what the harness reported: the session id,"
            f" tool call id, question and selection ({', '.join(EVIDENCE_KEYS)})",
        }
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
            if not nonce or not secrets.compare_digest(
                str(nonce).encode(), str(record.get("nonce")).encode()
            ):
                return {"ok": False, "error": "the nonce is not this challenge's; nothing answered"}
            if (record.get("act") == "grant_close") != (on_answered is not None):
                return {
                    "ok": False,
                    "error": "a close-grant ask is answered with its grant, and nothing else is",
                }
            record.update(
                state="answered" if on_answered is None else "used",
                answered_by=answered_by,
                answered_via=via,
                answered_at=moment.isoformat(),
                **({"answered_evidence": evidence} if evidence else {}),
                **({"used_at": moment.isoformat()} if on_answered is not None else {}),
            )
            landed = conn.execute(
                "UPDATE business_work_order_artifacts SET content = ?, updated_at = ?"
                " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = ?"
                " AND content = ?",
                (json.dumps(record), moment.isoformat(), work_order_id, _KEY + challenge_id, raw),
            ).rowcount
            if landed != 1:
                raise RuntimeError("challenge changed while answering; retry")
            if on_answered is not None:
                on_answered(conn, record, moment)
    except Exception as exc:  # noqa: BLE001 - the transaction rolls back: nothing is half-answered
        return {"ok": False, "error": f"challenge not answered: {type(exc).__name__}: {exc}"}
    return {"ok": True, "challenge": record}


def decline(
    work_order_id: str,
    challenge_id: str,
    *,
    db_path: Path,
    nonce: str,
    evidence: dict[str, Any],
    now: datetime | None = None,
) -> dict[str, Any]:
    """The operator chose NOT to: the ask is dead and nothing is confirmed, granted or spent."""
    try:
        moment = _now(now)
        with _connect(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            found = _read(conn, work_order_id, challenge_id)
            if found is None:
                return {"ok": False, "error": f"no challenge {challenge_id}"}
            raw, record = found
            if record.get("state") != "issued" or moment >= datetime.fromisoformat(
                record["expires_at"]
            ):
                return {"ok": False, "error": "the ask is not pending; the refusal changes nothing"}
            if not secrets.compare_digest(str(nonce).encode(), str(record.get("nonce")).encode()):
                return {"ok": False, "error": "the nonce is not this challenge's; nothing recorded"}
            record.update(
                state="declined", declined_at=moment.isoformat(), answered_evidence=evidence
            )
            landed = conn.execute(
                "UPDATE business_work_order_artifacts SET content = ?, updated_at = ?"
                " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = ?"
                " AND content = ?",
                (json.dumps(record), moment.isoformat(), work_order_id, _KEY + challenge_id, raw),
            ).rowcount
            if landed != 1:
                raise RuntimeError("challenge changed while declining; retry")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"challenge not declined: {type(exc).__name__}: {exc}"}
    return {
        "ok": False,
        "declined": True,
        "error": "the operator declined this ask; nothing is confirmed",
    }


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
        # The transcript of a harness-prompt answer can be tens of MB: it is read and checked BEFORE
        # the write lock is taken (the lock would stall every other writer for the read), and the
        # record is compared byte for byte under the lock, so only the answer that was checked is
        # spent.
        with _connect(db_path) as conn:
            seen = _read(conn, work_order_id, challenge_id)
        checked = seen[0] if seen else None
        unproved = None
        if seen and seen[1].get("state") == "answered":
            unproved = transcript_refusal(seen[1])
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
            if unproved:
                return {"ok": False, "error": unproved}
            if raw != checked:
                return {"ok": False, "error": "the answer changed while it was checked; retry"}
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
    return {
        "ok": True,
        "answer": challenge_id,
        "answered_by": record.get("answered_by"),
        "answered_via": record.get("answered_via"),
    }
