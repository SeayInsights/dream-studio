"""WO-AGENT-TELEMETRY: subagent (Task tool) invocations emit agent-identified events.

Claude Code exposes the subagent identity to the PostToolUse hook as
tool_input.subagent_type for the Task tool. The emitter now emits an
agent.execution.completed event stamping trace.agent_id; the agent dashboard
component reads those agent-identified events from the DuckDB events_fact projection
(the SQLite spine never carried agent_id — it was always NULL).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def _task_payload(subagent_type: str = "Explore") -> dict:
    payload: dict = {
        "session_id": "sess-1",
        "tool_name": "Task",
        "tool_input": {
            "subagent_type": subagent_type,
            "description": "run a search",
            "prompt": "sensitive user prompt text",
        },
        "tool_response": {"ok": True},
    }
    return payload


def test_agent_id_captured_when_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Task PostToolUse emits agent.execution.completed carrying the subagent
    identity as trace.agent_id."""
    from emitters.claude_code import emitter

    # Isolate from the DB/session — identity capture must not depend on them.
    monkeypatch.setattr(emitter, "get_active_project_id", lambda *a, **k: None)
    monkeypatch.setattr(emitter, "get_or_create_session_id", lambda *a, **k: "sess-1")

    envelopes = emitter.normalize_post_tool_use(_task_payload("Explore"))

    agent_events = [e for e in envelopes if e.event_type == "agent.execution.completed"]
    assert len(agent_events) == 1
    agent = agent_events[0]
    assert agent.trace.get("agent_id") == "Explore"
    assert agent.trace.get("agent_type") == "Explore"
    # The user prompt/description must not leak into the agent event payload.
    blob = json.dumps(agent.payload)
    assert "sensitive user prompt" not in blob


def test_no_agent_event_for_non_task_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-Task tool call emits no agent event (only tool.execution.completed)."""
    from emitters.claude_code import emitter

    monkeypatch.setattr(emitter, "get_active_project_id", lambda *a, **k: None)
    monkeypatch.setattr(emitter, "get_or_create_session_id", lambda *a, **k: "sess-1")

    payload = {
        "session_id": "sess-1",
        "tool_name": "Bash",
        "tool_input": {"command": "ls"},
        "tool_response": {"ok": True},
    }
    envelopes = emitter.normalize_post_tool_use(payload)
    assert not any(e.event_type == "agent.execution.completed" for e in envelopes)
    assert any(e.event_type == "tool.execution.completed" for e in envelopes)
