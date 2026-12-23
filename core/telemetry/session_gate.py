"""One turn's gate decisions, copied beside the turn.

The hash-chained audit log remains the record that can refuse an allow.
This copy stores the tool name, the capability that name belongs to, the
decision, and whether a person confirmed it. The tool's input is not stored.
A missing decision list is not a row.
"""

from __future__ import annotations

import json
from typing import Any

from canonical.events.envelope import CanonicalEventEnvelope
from canonical.events.types import EventType
from emitters.shared.spool_writer import write_envelopes

_SESSION_MAX = 128
_TOKEN_MAX = 80
_TOOL_MAX = 128
_MAX_DECISIONS = 64
_SHAPES = frozenset(
    {
        "read_files",
        "edit_files",
        "run_commands",
        "network",
        "git_commit",
        "git_push",
        "dream_studio",
        "agent_tools",
        "handoffs",
        "connections",
        "unknown",
    }
)
_PROFILES = frozenset({"reviewer", "builder", "research", "custom"})
_DECISIONS = frozenset({"allow", "deny"})
_KEYS = frozenset({"tool", "argument_shape", "decision", "owner_confirmed"})


class GateRejected(ValueError):
    """The report is not a turn whose decisions can be stored."""


def _plain(value: str, limit: int, label: str) -> str:
    text = value.strip()
    if not text or len(text) > limit or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise GateRejected(f"{label} must be 1 to {limit} characters with no control characters")
    return text


def _decision(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict) or set(item) != _KEYS:
        raise GateRejected(
            "a decision carries the tool, its capability, the decision, and whether a person confirmed it"
        )
    tool = item.get("tool")
    shape = item.get("argument_shape")
    decision = item.get("decision")
    confirmed = item.get("owner_confirmed")
    if not isinstance(tool, str) or not isinstance(shape, str) or not isinstance(decision, str):
        raise GateRejected("tool, argument_shape, and decision must be text")
    if not isinstance(confirmed, bool):
        raise GateRejected("owner_confirmed must be true or false")
    if shape not in _SHAPES:
        raise GateRejected("argument_shape must be a capability or unknown")
    if decision not in _DECISIONS:
        raise GateRejected("decision must be allow or deny")
    return {
        "tool": _plain(tool, _TOOL_MAX, "tool"),
        "argument_shape": shape,
        "decision": decision,
        "owner_confirmed": confirmed,
    }


def record_session_gate(
    *,
    session_id: str,
    report_token: str,
    decisions: list[Any],
    profile: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Write one ``session.gate.summary`` row and ingest it.

    ``report_token`` is the event id, so a retry of the same report does not
    add a second row. Counts are computed here. An empty list writes nothing.
    """
    session_id = _plain(session_id, _SESSION_MAX, "session")
    report_token = _plain(report_token, _TOKEN_MAX, "report token")
    if project_id is not None:
        project_id = _plain(project_id, _SESSION_MAX, "project")
    if profile is not None:
        profile = _plain(profile, _SESSION_MAX, "profile")
        if profile not in _PROFILES:
            raise GateRejected("profile must be reviewer, builder, research, or custom")
    if not isinstance(decisions, list) or not decisions:
        raise GateRejected("a turn with no decisions is not recorded")
    if len(decisions) > _MAX_DECISIONS:
        raise GateRejected(f"a turn records at most {_MAX_DECISIONS} decisions")
    stored = [_decision(item) for item in decisions]
    allow_count = sum(1 for item in stored if item["decision"] == "allow")
    deny_count = sum(1 for item in stored if item["decision"] == "deny")
    owner_count = sum(1 for item in stored if item["owner_confirmed"])
    payload: dict[str, Any] = {
        "report_token": report_token,
        "decisions": stored,
        "allow_count": allow_count,
        "deny_count": deny_count,
        "ask_count": 0,
        "owner_count": owner_count,
    }
    if profile is not None:
        payload["profile"] = profile
    trace: dict[str, Any] = {
        "session_id": session_id,
        "attribution_status": "partial" if project_id else "orphan",
    }
    if project_id:
        trace["project_id"] = project_id
    envelope = CanonicalEventEnvelope(
        event_id=report_token,
        event_type=EventType.SESSION_GATE_SUMMARY.value,
        session_id=session_id,
        payload=payload,
        project_id=project_id,
        trace=trace,
    )
    write_envelopes([envelope])
    from spool.ingestor import ingest_pending

    ingest_pending()
    return {
        "event_id": report_token,
        "session_id": session_id,
        "project_id": project_id,
        "profile": profile,
        "allow_count": allow_count,
        "deny_count": deny_count,
        "ask_count": 0,
        "owner_count": owner_count,
    }


def decisions_from_text(text: str) -> list[Any]:
    """Parse the decisions argument. Anything that is not a list is refused."""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise GateRejected("decisions must be a JSON list") from exc
    if not isinstance(parsed, list):
        raise GateRejected("decisions must be a JSON list")
    return parsed
