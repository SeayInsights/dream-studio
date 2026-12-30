"""The operator's pick in Claude Code's own question prompt, recorded as the confirmation of one ask.

WORK ORDER DEF-68. An ask (``ds work-order ask-operator``) can be confirmed at a real terminal
(``challenge-answer``). This module is the second carrier: the agent puts ONE ``AskUserQuestion``
in front of the operator, the harness renders it and hands the operator's selection to a
``PostToolUse`` hook, and the hook runs ``ds work-order record-prompt-answer`` with that payload
on stdin. The command lands here.

WHAT WAS MEASURED (Claude Code 2.1.331, a real session over the stream-json control protocol,
hooks configured in a temporary project; the evidence is in the pull request that added this):

- the ``PostToolUse`` payload for ``AskUserQuestion`` carries ``tool_input.questions`` and
  ``tool_response.answers``, a map from the question text to the selected option label, written
  by the harness from the selection and not by the model;
- a ``PreToolUse`` hook that returns ``permissionDecision: allow`` with ``updatedInput.answers``
  answers the question with no prompt shown, no ``PermissionRequest`` and no control request, and
  the ``PostToolUse`` payload that follows is byte-identical to the one for a person's selection
  (ids aside). So the payload alone never proves a person chose;
- Claude Code reloads hook edits in the settings files while a session runs, so an agent that can
  write ``.claude/settings.local.json`` can install such a hook for the session it is in.

WHAT THIS PROVES, AND WHAT IT DOES NOT. It accepts a payload only when the question is the exact
text of one pending, unexpired, unspent ask, the options are exactly the confirm and decline
labels, the harness reports the confirm label as the selection, and no other ``PreToolUse`` or
``PermissionRequest`` hook that could answer the question is configured in a settings file ``ds``
can read (user, project, project-local, managed). That makes a confirmation the agent did not
intend impossible by accident. It does not make one impossible on purpose: the command cannot tell
the harness's hook process from an agent that pipes a hand-written payload into it, a hook the
agent added is invisible once it removes itself, and hooks from plugins, ``--settings`` and skill
frontmatter and an SDK ``canUseTool`` host are not read. The record says ``harness-prompt`` and
carries the session, tool call and the settings files checked, so the close event shows how the
operator confirmed. It is the same limit as the terminal carrier, not a security boundary.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from core.work_orders import close_grant, owner_challenge

SOURCE = "harness-prompt"
TOOL = "AskUserQuestion"
#: The first words of the question. A question without it is some other question and is ignored.
MARKER = "DREAM STUDIO CONFIRMATION"
DECLINE_LABEL = "Do not"
_NONCE = re.compile(r"\b[0-9a-f]{32}\b")
#: Events whose hooks can answer an AskUserQuestion for the operator.
_ANSWERING_EVENTS = ("PreToolUse", "PermissionRequest")


def _managed_settings() -> list[Path]:
    """Where Claude Code reads organisation policy from on this machine."""
    if sys.platform == "win32":
        base = Path(os.environ.get("ProgramW6432") or r"C:\Program Files") / "ClaudeCode"
    elif sys.platform == "darwin":
        base = Path("/Library/Application Support/ClaudeCode")
    else:
        base = Path("/etc/claude-code")
    return [base / "managed-settings.json", *sorted((base / "managed-settings.d").glob("*.json"))]


def confirm_label(record: dict[str, Any]) -> str:
    act = {v: k for k, v in owner_challenge.ASK_ACTS.items()}[record["act"]]
    return f"Confirm {act} for {record['work_order_id']}"


def question_text(record: dict[str, Any]) -> str:
    """The one line the operator reads: the act, work order, kind and words, id, nonce, expiry."""
    return f"{MARKER}. " + " ".join(owner_challenge.describe(record).split())


def prompt_for(record: dict[str, Any]) -> dict[str, Any]:
    """The AskUserQuestion the agent puts to the operator, to the letter."""
    return {
        "tool": TOOL,
        "question": question_text(record),
        "header": "Confirm",
        "multiSelect": False,
        "options": [
            {"label": confirm_label(record), "description": "Record this one confirmation"},
            {"label": DECLINE_LABEL, "description": "Refuse it; this ask is then dead"},
        ],
    }


def _hooks_in(path: Path) -> tuple[list[str], str | None]:
    """The hooks in one settings file that could answer the question, or why it cannot be read."""
    if not path.is_file():
        return [], None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        groups_by_event = data.get("hooks") or {}
        if not isinstance(groups_by_event, dict):
            raise ValueError("hooks is not an object")
        found = []
        for event in _ANSWERING_EVENTS:
            for group in groups_by_event.get(event) or []:
                matcher = group.get("matcher")
                if matcher not in (None, "", "*"):
                    try:
                        if not re.search(matcher, TOOL):
                            continue
                    except re.error:
                        pass  # a matcher that cannot be read is assumed to match
                found.append(f"{event} hook in {path}")
        return found, None
    except Exception as exc:  # noqa: BLE001 - a settings file that cannot be read cannot be cleared
        return [], f"{path} cannot be read ({type(exc).__name__}: {exc})"


def answering_hooks(
    cwd: str | None, *, config_root: Path, managed: list[Path] | None = None
) -> dict[str, Any]:
    """Hooks configured in the settings files ``ds`` can read that could answer the question.

    ``checked`` lists every file looked at. A project's files are read from the payload's working
    directory up to the first directory with a ``.git``. Anything that cannot be read is a problem,
    not a pass.
    """
    files = [config_root / "settings.json"]
    here = Path(cwd).resolve() if cwd else None
    while here is not None:
        files += [here / ".claude" / "settings.json", here / ".claude" / "settings.local.json"]
        if (here / ".git").exists() or here.parent == here:
            break
        here = here.parent
    files += _managed_settings() if managed is None else managed
    found: list[str] = []
    for path in files:
        hooks, problem = _hooks_in(path)
        found += hooks + ([problem] if problem else [])
    return {"answering": found, "checked": [str(p) for p in files if p.is_file()]}


def _find_ask(db_path: Path, nonce: str) -> tuple[str, dict[str, Any]] | None:
    from core.event_store.studio_db import _connect

    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT work_order_id, content FROM business_work_order_artifacts"
            " WHERE kind = 'operator_decision' AND instance_key LIKE 'challenge:%'"
            " AND content LIKE ?",
            (f"%{nonce}%",),  # a prefilter: the nonce is hex, and it is compared exactly below
        ).fetchall()
    asks = [
        (wo, rec)
        for wo, raw in rows
        for rec in [json.loads(raw)]
        if rec.get("nonce") == nonce and rec.get("act") in owner_challenge.ASK_ACTS.values()
    ]
    return asks[0] if len(asks) == 1 else None


def _refuse(why: str) -> dict[str, Any]:
    return {"ok": False, "error": why}


def record(
    raw: str,
    *,
    db_path: Path,
    config_root: Path,
    managed: list[Path] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record the operator's selection from a ``PostToolUse`` hook payload, for one ask.

    A question that is not one of ours (no ``MARKER``) is not an error: the hook fires for every
    question the agent asks, so it is acknowledged and nothing is recorded. A question that is
    ours and does not match a pending ask exactly is a refusal that names why.
    """
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except ValueError as exc:
        return _refuse(f"stdin is not a hook payload ({exc})")
    if payload.get("hook_event_name") != "PostToolUse" or payload.get("tool_name") != TOOL:
        return _refuse(f"only a PostToolUse payload for {TOOL} is a confirmation")
    tool_input, response = payload.get("tool_input"), payload.get("tool_response")
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    if not (isinstance(questions, list) and len(questions) == 1 and isinstance(questions[0], dict)):
        return _refuse("the payload does not carry exactly one question")
    asked = questions[0]
    text = " ".join(str(asked.get("question", "")).split())
    if not text.startswith(MARKER):
        return {"ok": True, "recorded": False, "note": "not a Dream Studio confirmation"}
    answers = response.get("answers") if isinstance(response, dict) else None
    if not isinstance(answers, dict) or answers != (tool_input.get("answers") or answers):
        return _refuse("the payload carries no selection from the harness")
    selected = answers.get(asked.get("question"))
    nonces = _NONCE.findall(text)
    found = _find_ask(db_path, nonces[0]) if len(set(nonces)) == 1 else None
    if found is None:
        return _refuse("the question names no pending ask (its nonce is not an ask's)")
    work_order_id, ask = found
    if text != question_text(ask):
        return _refuse("the question is not the exact words of the ask; nothing recorded")
    wanted = [confirm_label(ask), DECLINE_LABEL]
    labels = [o.get("label") for o in asked.get("options") or [] if isinstance(o, dict)]
    if labels != wanted or asked.get("multiSelect") not in (False, None):
        return _refuse(f"the options are not exactly {wanted}; nothing recorded")
    evidence = {
        "session_id": payload.get("session_id"),
        "tool_use_id": payload.get("tool_use_id"),
        "permission_mode": payload.get("permission_mode"),
        "selected": selected,
    }
    if selected != wanted[0]:
        if selected == DECLINE_LABEL:
            return owner_challenge.decline(
                work_order_id,
                ask["challenge_id"],
                db_path=db_path,
                nonce=ask["nonce"],
                evidence=evidence,
                now=now,
            )
        return _refuse("the selection is not the confirm option; nothing recorded")
    checked = answering_hooks(payload.get("cwd"), config_root=config_root, managed=managed)
    if checked["answering"]:
        return _refuse(
            "a hook that could answer the question without the operator is configured, so a"
            " selection proves nothing: " + "; ".join(checked["answering"])
        )
    evidence["settings_checked"] = checked["checked"]
    answered = dict(
        db_path=db_path,
        answered_by=getpass.getuser(),
        nonce=ask["nonce"],
        via=SOURCE,
        evidence=evidence,
        now=now,
    )
    if ask["act"] == "grant_close":
        return close_grant.answer_grant_ask(work_order_id, ask["challenge_id"], **answered)
    return owner_challenge.answer(work_order_id, ask["challenge_id"], **answered)


__all__ = ["record", "prompt_for", "question_text", "confirm_label", "answering_hooks"]
