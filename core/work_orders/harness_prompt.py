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

THE OUTCOME IS CHECKED, NOT THE PAYLOAD (review of #1163). A payload piped into
``record-prompt-answer`` is text any same-user shell can write, and it opened every operator-only
act. So ``record`` stores only a LABEL (``harness-prompt``) with the session and tool call the
payload claims, and the act that CONSUMES the confirmation (a close grant, ``close --message``,
``close --force``) calls ``transcript_problem``: it finds Claude Code's own transcript for that
session, derived here from the ask's config root and the session id (a glob of
``projects/*/<session id>.jsonl``; the project folder name is not rebuilt, its drive-letter case
differs between VS Code and the CLI) and never from the payload, and requires the model's
``AskUserQuestion`` call (an ``assistant`` line) with this ask's exact question, header, options
and descriptions, and after it its tool result (a ``user`` line) with ``permissionDecision``
``accept`` from ``user_temporary`` (a person, or an SDK host, made the decision) and the confirm
option as the answer. Claude Code also writes ``api-request-blob`` lines that re-embed the same
blocks; they are copies and never count. A ``PreToolUse`` hook's answer has ``source: hook`` and
is refused, whatever installed the hook (measured; a ``PermissionRequest`` hook's answer was not
observed and is refused only because its source is not ``user_temporary``). It runs at consume
time because the transcript line is not written yet when the ``PostToolUse`` hook runs
(measured), and before the authority write lock is taken. Anything not found, not readable or not
matching is a refusal that says why. The file is streamed, so a transcript of hundreds of MB costs
time, not memory.

WHO CHOOSES THE ROOT (work order DEF-79). The config root the transcript is read from is the one
the ASK records (``pinned_root``): ``ask-operator`` writes the root of the process that raised it,
``record`` refuses unless the recording hook, which Claude Code itself launches, runs under the
same root, and the spending act reads only that root and ignores its own ``CLAUDE_CONFIG_DIR``.
So an agent cannot record under the real root and then spend with an environment pointing at a
directory holding a transcript it wrote. It can still raise the ask under a root of its own and
run ``record-prompt-answer`` itself under that root, since the agent runs both commands: the root
is chosen by whoever raises the ask, which is the agent. The hook's agreement only stops a genuine
confirmation landing under a root other than the ask's. That is a same-user residual like the
others below.

WHAT THIS PROVES: Claude Code recorded a person-answered permission decision for this exact
question. WHAT IT DOES NOT: an agent that can append a line to the transcript file as the same
user can forge one; an SDK ``canUseTool`` host that answers is recorded as ``user_temporary`` too;
and a transcript that is absent (a session run without one) means no confirmation. It does not
prove the person saw or understood the intended act; an agent that plants the same session id in a
second project folder makes the lookup refuse (it can block a real confirmation); and a
hand-written ``Do not`` payload needs no transcript and can kill a pending ask (a nuisance, never a
confirmation). The hook-file scan in ``record`` is a second, cheaper check on top. It is a
recorded label plus a cross-check, not a security boundary.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from core.work_orders import close_grant, owner_challenge

SOURCE = "harness-prompt"
TOOL = "AskUserQuestion"
#: The first words of the question. A question without it is some other question and is ignored.
MARKER = "DREAM STUDIO CONFIRMATION"
DECLINE_LABEL = "Do not"
LIMIT_NOTE = (
    "This is a recorded label plus a cross-check of Claude Code's own transcript (a person made"
    " the permission decision), not a security boundary: an agent that can write a transcript"
    " line as the same user, or an SDK host that answers for the operator, is not caught."
)
#: What ``record`` reports for a confirmation it stored: a label, not yet a proof.
RECORDED_STATE = "recorded-unproved"
RECORDED_NOTE = (
    "Recorded as an unproved label. Nothing here shows a person chose: a payload is text any"
    " same-user shell can write. The act that spends it (a close grant, close --message,"
    " close --force) checks Claude Code's own transcript then, and refuses without it."
)
_NONCE = re.compile(r"\b[0-9a-f]{32}\b")
#: A hook payload is a few KB; a transcript of a long session is hundreds of MB.
MAX_PAYLOAD = 1 << 20
#: The most bytes of one transcript that are scanned. The file is streamed, so this bounds time, not
#: memory; a real transcript on the operator's machine was already 189 MiB.
_MAX_TRANSCRIPT = 1 << 30
#: The longest transcript line that is held in memory (the api-request-blob copies are the big ones).
_MAX_LINE = 64 << 20
_RETRY = "the line for the answer can be a moment behind, so retry before concluding it is absent"
#: Permission modes in which no real ``permissionDecision.source`` has been captured (all measured
#: data is the default mode); a refusal under one names the terminal route.
_UNMEASURED_MODES = ("bypassPermissions", "auto", "plan", "acceptEdits", "dontAsk")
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
        "limit": LIMIT_NOTE,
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
    project_dirs: list[str], *, config_root: Path, managed: list[Path] | None = None
) -> dict[str, Any]:
    """Hooks configured in the settings files ``ds`` can read that could answer the question.

    ``checked`` lists every file looked at. Each project directory's files are read from it up to
    the first directory with a ``.git``. With no project directory at all the project's files
    cannot be cleared, and that is a problem, not a pass. Anything that cannot be read is too.
    """
    files = [config_root / "settings.json"]
    problems: list[str] = []
    if not project_dirs:
        problems.append("no project directory is known, so the project's settings cannot be read")
    for project in project_dirs:
        here: Path | None = Path(project).resolve()
        while here is not None:
            files += [here / ".claude" / "settings.json", here / ".claude" / "settings.local.json"]
            if (here / ".git").exists() or here.parent == here:
                break
            here = here.parent
    files += _managed_settings() if managed is None else managed
    found = list(problems)
    for path in dict.fromkeys(files):
        hooks, problem = _hooks_in(path)
        found += hooks + ([problem] if problem else [])
    return {"answering": found, "checked": [str(p) for p in dict.fromkeys(files) if p.is_file()]}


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


def _transcripts(config_root: Path, session_id: str) -> list[Path]:
    """The transcript files of one session under ``<config root>/projects/<project>/``.

    Derived here from the config root and the session id alone, never from a path in a payload.
    Claude Code writes ``projects/<project>/<session id>.jsonl`` (documented, and seen in the
    operator's own transcripts); the project directory name is not rebuilt, so a session moved with
    ``/cd`` or opened from a worktree is still found. Set-aside copies (``.orphaned-...``,
    ``.superseded-...``) have other names and are not read.
    """
    return [p for p in (config_root / "projects").glob(f"*/{session_id}.jsonl") if p.is_file()]


def _lines_for(path: Path, use_id: str, limit: int) -> tuple[list[tuple[int, str]], str | None]:
    """The lines of one transcript that mention a tool call id, with their positions, or why not.

    The file is STREAMED a line at a time and only the lines that carry the id are kept and decoded,
    so memory does not grow with the transcript (a real one is already 189 MiB; reading it whole
    took about 1 GiB). The cap is on the bytes scanned, not on the size of the file on disk. A line
    is a run of bytes up to ``\\n`` (not ``str.splitlines``, which also breaks on U+2028 and the
    like that JSON leaves raw inside a string). A leading UTF-8 byte order mark is accepted: no
    writer of these files adds one, and refusing it would refuse a genuine confirmation for an
    encoding detail that proves nothing either way.
    """
    needle = use_id.encode("utf-8")
    kept: list[tuple[int, str]] = []
    scanned = number = 0
    try:
        with path.open("rb") as handle:
            while chunk := handle.readline(_MAX_LINE + 1):
                scanned += len(chunk)
                if scanned > limit:
                    return [], "the transcript is too large to check"
                if len(chunk) > _MAX_LINE and not chunk.endswith(b"\n"):
                    # A line longer than any real one is not held: it is skipped, unless it carries
                    # the id (an id split across two reads is found through the carried tail).
                    carried = chunk[-len(needle) :]
                    found = needle in chunk
                    while tail := handle.readline(_MAX_LINE):
                        scanned += len(tail)
                        if scanned > limit:
                            return [], "the transcript is too large to check"
                        found = found or needle in carried + tail
                        carried = tail[-len(needle) :]
                        if tail.endswith(b"\n"):
                            break
                    if found:
                        return (
                            [],
                            f"a transcript line that carries the tool call is over {_MAX_LINE} bytes",
                        )
                elif needle in chunk:
                    text = chunk.decode("utf-8-sig" if number == 0 else "utf-8")
                    kept.append((number, text))
                number += 1
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"the transcript cannot be read ({type(exc).__name__})"
    return kept, None


def pinned_root(ask: dict[str, Any]) -> tuple[Path | None, str | None]:
    """The Claude Code config root this ask was raised under, or why the ask names none.

    THE ROOT IS PINNED TO THE ASK. ``ds work-order ask-operator`` writes the root of the process
    that raised it (``CLAUDE_CONFIG_DIR``, else the active profile's, else ``~/.claude``) into the
    ask, and the transcript is looked for there and nowhere else. The process that SPENDS the
    confirmation is never asked: its environment is whatever the caller sets, and an agent that
    could choose the root at spend time would point it at a directory holding a transcript it wrote
    itself. What this does not do: the process that raises the ask chooses the root, and the agent
    runs that process, so an agent can raise an ask under a root of its own and write a transcript
    there; ``record`` only requires the recording hook (Claude Code's own process) to agree with it.
    """
    root = ask.get("config_root")
    if not isinstance(root, str) or not root or not Path(root).is_absolute():
        return None, (
            "this ask records no usable Claude Code config root (it was raised by an older ds, or"
            " by hand); raise a new ask"
        )
    return Path(root), None


def _mode_note(mode: Any) -> str:
    """Said when the session ran in a mode whose permission decisions have not been measured."""
    if mode in _UNMEASURED_MODES:
        return (
            f"; the session ran in permission mode {mode!r}, in which what a person's answer looks"
            " like in the transcript has not been measured, so a genuine confirmation can be"
            " refused here: confirm at a terminal with `ds work-order challenge-answer`"
        )
    return ""


def _same_root(left: str, right: str | Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def transcript_problem(
    ask: dict[str, Any], evidence: Any, *, max_bytes: int | None = None
) -> str | None:
    """Why the harness' own transcript does not show a person confirming this ask, or ``None``.

    Run when the confirmation is CONSUMED (a close, a force-close, a message close), because the
    transcript line for a tool result is not written yet when the ``PostToolUse`` hook runs. It
    requires, for the session and tool call the hook claimed, in one non-sidechain transcript the
    session owns: the model's ``AskUserQuestion`` call (an ``assistant`` line) carrying this ask's
    exact question, header, options and descriptions and ``multiSelect`` off; and, after it, the one
    tool result (a ``user`` line) for it, whose ``permissionDecision`` is ``accept`` from
    ``user_temporary`` (a permission decision a person or host made; a hook's is ``source: hook``)
    and whose answers map the question to the confirm option. Only ``assistant`` and ``user`` lines
    count: Claude Code also writes ``api-request-blob`` lines that re-embed the same blocks. Anything
    it cannot find, read or parse is a refusal. An agent that can append a line to that file as the
    same user, or an SDK host answering ``canUseTool``, is not caught. The transcript is looked for
    under the config root recorded with the ask (``pinned_root``), never under this process's own.
    """
    why = "the harness' own transcript does not show the operator confirming this ask: "
    config_root, unpinned = pinned_root(ask)
    if config_root is None:
        return why + str(unpinned)
    if not isinstance(evidence, dict):
        return why + "no session or tool call was recorded with the answer"
    try:
        session = str(uuid.UUID(str(evidence.get("session_id"))))
    except ValueError:
        return why + "the recorded session id is not a session id"
    use_id = evidence.get("tool_use_id")
    if not isinstance(use_id, str) or not use_id:
        return why + "no tool call id was recorded with the answer"
    found = _transcripts(config_root, session)
    if len(found) != 1:
        return why + (
            f"{len(found)} transcripts of session {session} under {config_root / 'projects'}"
            f" (none is written for a session run without a transcript; {_RETRY})"
        )
    lines, unread = _lines_for(
        found[0], use_id, _MAX_TRANSCRIPT if max_bytes is None else max_bytes
    )
    if unread:
        return why + unread
    calls: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    results: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    misplaced = sidechain = 0
    for number, line in lines:
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        # Only the two lines Claude Code writes for a tool call count; its api-request-blob and
        # api-request lines re-embed the same blocks and are copies, not events.
        kind = entry.get("type") if isinstance(entry, dict) else None
        if kind not in ("assistant", "user"):
            continue
        message = entry.get("message")
        role = message.get("role") if isinstance(message, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            is_call = block.get("type") == "tool_use" and block.get("id") == use_id
            is_result = block.get("type") == "tool_result" and block.get("tool_use_id") == use_id
            if not (is_call or is_result):
                continue
            sidechain += entry.get("isSidechain") is True
            home = ("assistant", calls) if is_call else ("user", results)
            if kind == home[0] and role == home[0]:
                home[1].append((number, entry, block))
            else:
                misplaced += 1
    if sidechain:
        return why + f"tool call {use_id} is in a sidechain (a sub-agent's), not the operator's"
    if misplaced:
        return why + f"tool call {use_id} appears on a line of the wrong role"
    if len(calls) != 1 or len(results) != 1:
        refusal = (
            f"{len(calls)} AskUserQuestion calls and {len(results)} results carry tool call"
            f" {use_id} (one of each is needed)"
        )
        # The call line is written when the model asks; the result line only once the operator has
        # answered, and it can trail the hook. That one case is a wait, not a refusal for good.
        return why + refusal + (f"; {_RETRY}" if len(calls) == 1 and not results else "")
    (call_at, _, call), (result_at, result, result_block) = calls[0], results[0]
    if call_at >= result_at:
        return why + f"the result of tool call {use_id} is not after the call"
    questions = (call.get("input") or {}).get("questions")
    first = questions[0] if isinstance(questions, list) and len(questions) == 1 else None
    if call.get("name") != TOOL or not isinstance(first, dict):
        return why + f"tool call {use_id} is not one {TOOL} call with one question"
    wanted = prompt_for(ask)
    options = [
        {"label": o.get("label"), "description": o.get("description")}
        for o in first.get("options") or []
        if isinstance(o, dict)
    ]
    if (
        " ".join(str(first.get("question")).split()) != wanted["question"]
        or first.get("header") != wanted["header"]
        or first.get("multiSelect", False) is not False
        or options != wanted["options"]
    ):
        return why + (
            "the question the model asked is not this ask's exact words, header, options and"
            " descriptions"
        )
    confirm = wanted["options"][0]["label"]
    decision = result.get("permissionDecision")
    if not isinstance(decision, dict) or decision.get("decision") != "accept":
        return why + "the tool result carries no accepted permission decision"
    if decision.get("source") != "user_temporary":
        return why + (
            f"the question was answered by source {decision.get('source')!r}, not by a person"
            " (a hook's answer says source 'hook')" + _mode_note(evidence.get("permission_mode"))
        )
    outcome = result.get("toolUseResult")
    answers = outcome.get("answers") if isinstance(outcome, dict) else None
    if (
        result_block.get("is_error")
        or not isinstance(answers, dict)
        or answers != {first.get("question"): confirm}
    ):
        return why + "the recorded answer is not the confirm option for this question"
    if result.get("sessionId") not in (None, session):
        return why + "the transcript line belongs to another session"
    return None


def record(
    raw: str,
    *,
    db_path: Path,
    config_root: Path,
    project_dir: str | None = None,
    managed: list[Path] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record the operator's selection from a ``PostToolUse`` hook payload, for one ask.

    A question that is not one of ours (no ``MARKER``) is not an error: the hook fires for every
    question the agent asks, so it is acknowledged and nothing is recorded. A question that is
    ours and does not match a pending ask exactly is a refusal that names why. What is recorded is
    a LABEL plus the claimed session and tool call; whether a person answered is checked later, in
    ``transcript_problem``, when the confirmation is consumed.
    """
    if len(raw) > MAX_PAYLOAD:
        return _refuse(f"the payload is over {MAX_PAYLOAD} bytes; a hook payload is not that large")
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except (ValueError, RecursionError) as exc:
        return _refuse(f"stdin is not a hook payload ({type(exc).__name__})")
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
    # Several 32-hex words can be in one question (an ask's own words may quote another ask's
    # nonce), so each is tried and the ask whose exact question this is wins.
    candidates = [_find_ask(db_path, n) for n in dict.fromkeys(_NONCE.findall(text))]
    candidates = [c for c in candidates if c is not None]
    if not candidates:
        return _refuse("the question names no pending ask (its nonce is not an ask's)")
    exact = [c for c in candidates if text == question_text(c[1])]
    if not exact:  # two asks cannot share a question: each carries its own nonce
        return _refuse("the question is not the exact words of the ask; nothing recorded")
    work_order_id, ask = exact[0]
    wanted = prompt_for(ask)
    if asked != {
        **{k: wanted[k] for k in ("header", "multiSelect", "options")},
        "question": asked.get("question"),
    }:
        return _refuse(
            "the header, options (labels and descriptions) or multiSelect differ from the ask's"
            f" harness_prompt; nothing recorded. Options must be exactly {wanted['options']}"
        )
    labels = [o["label"] for o in wanted["options"]]
    evidence = {
        "session_id": payload.get("session_id"),
        "tool_use_id": payload.get("tool_use_id"),
        "permission_mode": payload.get("permission_mode"),
        "question": text,
        "selected": selected,
    }
    if selected != labels[0]:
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
    pinned, unpinned = pinned_root(ask)
    if pinned is None:
        return _refuse(str(unpinned))
    if not _same_root(str(pinned), config_root):
        return _refuse(
            f"this hook runs under Claude Code config root {config_root}, but the ask was raised"
            f" under {pinned}, and a confirmation is read from the root the ask names; raise the"
            " ask from the session that will confirm it. Nothing recorded"
        )
    evidence["config_root"] = str(pinned)
    projects = [d for d in (project_dir, payload.get("cwd")) if isinstance(d, str) and d]
    try:
        checked = answering_hooks(projects, config_root=config_root, managed=managed)
    except (OSError, ValueError) as exc:
        return _refuse(f"the settings files cannot be checked ({type(exc).__name__})")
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
        result = close_grant.answer_grant_ask(work_order_id, ask["challenge_id"], **answered)
    else:
        result = owner_challenge.answer(work_order_id, ask["challenge_id"], **answered)
    if result.get("ok"):
        # The record's own state names stay (``answered``, ``granted``): the code that spends them
        # relies on them. What the hook prints says what it is: nothing has proved a person chose.
        result = {**result, "state": RECORDED_STATE, "note": RECORDED_NOTE}
    return result


__all__ = [
    "record",
    "prompt_for",
    "question_text",
    "confirm_label",
    "answering_hooks",
    "pinned_root",
    "transcript_problem",
]
