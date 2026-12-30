"""The MCP server: protocol handling, auth, and the curated tool registry.

Curated by design (see integrations/mcp/tools.py's module docstring): reads are open and
writes are capability-gated. This covers the JSON-RPC message handler in isolation (no HTTP),
the bearer-token
auth helpers, and the FastAPI transport wiring end to end via TestClient.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pytest

from integrations.mcp import auth
from integrations.mcp.app import build_app
from integrations.mcp.server import handle_message
from integrations.mcp.tools import TOOLS, TOOLS_BY_NAME
from interfaces.cli.commands.mcp import register

# ── protocol handler (no HTTP) ──────────────────────────────────────────────


def test_initialize_returns_protocol_version_and_capabilities():
    resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert resp["id"] == 1
    assert resp["result"]["protocolVersion"]
    assert resp["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert resp["result"]["serverInfo"]["name"] == "dream-studio"


def test_initialized_notification_gets_no_response():
    resp = handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert resp is None


def test_an_arbitrary_notification_gets_no_response():
    """No `id` on a message means no response is ever sent, per JSON-RPC 2.0 -- not
    just for the one notification method this server recognizes by name."""
    resp = handle_message({"jsonrpc": "2.0", "method": "notifications/whatever"})
    assert resp is None


def test_tools_list_names_every_registered_tool():
    resp = handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in resp["result"]["tools"]}
    assert names == {t.name for t in TOOLS}
    assert "ds_skill_list" not in names


def test_every_tool_carries_a_description_and_input_schema():
    resp = handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    for tool in resp["result"]["tools"]:
        assert tool["description"], f"{tool['name']} has no description"
        assert tool["inputSchema"]["type"] == "object"


def test_tools_call_on_a_readonly_tool_succeeds():
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "ds_doctor", "arguments": {}},
        }
    )
    result = resp["result"]
    assert result["isError"] is False
    payload = json.loads(result["content"][0]["text"])
    assert isinstance(payload, dict)


def test_tools_call_unknown_tool_is_refused_as_invalid_params():
    resp = handle_message(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "not_a_real_tool"}}
    )
    assert "error" in resp
    assert resp["error"]["code"] == -32602


def test_tools_call_missing_required_argument_is_invalid_params_not_a_crash():
    """A required argument missing is the caller's mistake, not a server fault -- it comes
    back as a JSON-RPC invalid-params error naming the argument (the advertised schema is
    enforced before any handler runs), never raised out of handle_message."""
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "ds_project_status", "arguments": {}},
        }
    )
    assert resp["error"]["code"] == -32602
    assert "project_id" in resp["error"]["message"]


def test_unknown_method_is_method_not_found():
    resp = handle_message({"jsonrpc": "2.0", "id": 6, "method": "resources/list"})
    assert resp["error"]["code"] == -32601


def test_non_jsonrpc_message_is_invalid_request():
    resp = handle_message({"id": 7, "method": "initialize"})
    assert resp["error"]["code"] == -32600


def test_every_tool_handler_reports_an_exception_as_isError_not_a_raise():
    """A handler that raises (bad SQLite path, missing authority, whatever) must
    become an isError tool result over the wire, never propagate out of the RPC
    layer -- a network client cannot see a Python traceback.

    The root identity is passed on every call so a capability-gated tool's own
    permission check (a JSON-RPC-level `error`, not a tool result -- see
    test_capability_gated_tool_denies_an_identity_without_it) never masks what this
    test actually checks: the HANDLER's own behavior once it's reached.
    """
    root = auth.Identity(name="operator", capabilities=None)
    for tool in TOOLS:
        required = [
            name
            for name, spec in tool.input_schema.get("properties", {}).items()
            if name in tool.input_schema.get("required", [])
        ]
        # Calling with no arguments either succeeds (no required args) or comes back
        # as an isError result -- either way handle_message must not raise.
        resp = handle_message(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": tool.name, "arguments": {}},
            },
            identity=root,
        )
        if required:
            # The advertised schema is enforced before the handler: a missing required
            # argument is invalid params (a JSON-RPC error), not a tool result.
            assert resp["error"]["code"] == -32602, f"{tool.name}: {resp}"
        else:
            assert "result" in resp, f"{tool.name} raised out of handle_message: {resp}"


# ── a real authority with one work order ──


@pytest.fixture
def bootstrapped_home(tmp_path):
    """A home with a real SQLite authority carrying one real, undispatched work order."""
    import sqlite3

    from core.config.sqlite_bootstrap import bootstrap_database
    from core.installed_runtime import resolve_installed_runtime_paths

    home = tmp_path / "ds_home"
    # A directory that exists on every platform: review refuses a work order whose
    # declared project_path is not a directory, and "/tmp" resolves to a path that
    # only exists on some machines.
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    db_path = resolve_installed_runtime_paths(dream_studio_home=home).sqlite_path
    bootstrap_database(db_path)
    now = "2026-01-01T00:00:00+00:00"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, "
        "project_path, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("proj-1", "p", "p", "active", str(project_dir), now, now),
    )
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, "
        "title, description, status, work_order_type, created_at, updated_at) "
        "VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?)",
        ("wo-real", "proj-1", "t", "d", "in_progress", "infrastructure", now, now),
    )
    conn.commit()
    conn.close()
    return home


# ── work-order task mutations (capability-gated) ────────────────────────────


@pytest.fixture
def bootstrapped_home_with_task(bootstrapped_home):
    """bootstrapped_home's work order, plus one real task on it."""
    import sqlite3

    from core.installed_runtime import resolve_installed_runtime_paths

    db_path = resolve_installed_runtime_paths(dream_studio_home=bootstrapped_home).sqlite_path
    now = "2026-01-01T00:00:00+00:00"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, "
        "description, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("task-real", "wo-real", "proj-1", "t", "d", "created", now, now),
    )
    conn.commit()
    conn.close()
    return bootstrapped_home


def _mcp_client_identity(name="fulcrum", capabilities=("work_order:task_mutate",)):
    return auth.Identity(name=name, capabilities=frozenset(capabilities))


def test_task_start_denies_an_identity_without_the_capability(bootstrapped_home_with_task):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_task_start",
                "arguments": {"work_order_id": "wo-real", "task_id": "task-real"},
            },
        },
        dream_studio_home=bootstrapped_home_with_task,
        identity=auth.Identity(name="reader-only", capabilities=frozenset({"verified_run:read"})),
    )
    assert resp["error"]["code"] == -32001


def test_task_start_succeeds_for_an_identity_with_the_capability(bootstrapped_home_with_task):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_task_start",
                "arguments": {"work_order_id": "wo-real", "task_id": "task-real"},
            },
        },
        dream_studio_home=bootstrapped_home_with_task,
        identity=_mcp_client_identity(),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["status"] == "in_progress"


def test_task_start_attributes_the_emitted_event_to_the_calling_client(
    bootstrapped_home_with_task, monkeypatch
):
    captured = []
    import spool.writer as _writer

    monkeypatch.setattr(
        _writer, "write_event", lambda envelope, root=None: captured.append(envelope)
    )
    handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_task_start",
                "arguments": {"work_order_id": "wo-real", "task_id": "task-real"},
            },
        },
        dream_studio_home=bootstrapped_home_with_task,
        identity=_mcp_client_identity(name="fulcrum"),
    )
    assert len(captured) == 1
    assert captured[0]["trace"]["mcp_client"] == "fulcrum"


def test_task_done_succeeds_for_an_identity_with_the_capability(bootstrapped_home_with_task):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_task_done",
                "arguments": {"work_order_id": "wo-real", "task_id": "task-real"},
            },
        },
        dream_studio_home=bootstrapped_home_with_task,
        identity=_mcp_client_identity(),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is True


def test_task_done_denies_an_identity_without_the_capability(bootstrapped_home_with_task):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_task_done",
                "arguments": {"work_order_id": "wo-real", "task_id": "task-real"},
            },
        },
        dream_studio_home=bootstrapped_home_with_task,
        identity=auth.Identity(name="reader-only", capabilities=frozenset({"verified_run:read"})),
    )
    assert resp["error"]["code"] == -32001


def test_task_mutations_work_for_the_root_identity_too(bootstrapped_home_with_task):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_task_start",
                "arguments": {"work_order_id": "wo-real", "task_id": "task-real"},
            },
        },
        dream_studio_home=bootstrapped_home_with_task,
        identity=auth.Identity(name="operator", capabilities=None),
    )
    assert resp["result"]["isError"] is False


# ── ds_project_create (capability-gated) ────────────────────────────────────


def test_project_create_denies_an_identity_without_the_capability(bootstrapped_home):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ds_project_create", "arguments": {"name": "New Project"}},
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="reader-only", capabilities=frozenset({"verified_run:read"})),
    )
    assert resp["error"]["code"] == -32001


def test_project_create_succeeds_and_carries_registered_by(bootstrapped_home):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_project_create",
                "arguments": {"name": "New Project", "description": "d"},
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"project:create"})),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["name"] == "New Project"
    assert payload["registered_by"] == "fulcrum"


def test_milestone_create_denies_an_identity_without_the_capability(bootstrapped_home):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_milestone_create",
                "arguments": {"project_id": "proj-1", "title": "m", "description": "x" * 60},
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="reader-only", capabilities=frozenset({"verified_run:read"})),
    )
    assert resp["error"]["code"] == -32001


def test_milestone_create_succeeds_and_attributes_the_emitted_event(bootstrapped_home, monkeypatch):
    captured = []
    import spool.writer as _writer

    monkeypatch.setattr(
        _writer, "write_event", lambda envelope, root=None: captured.append(envelope)
    )
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_milestone_create",
                "arguments": {
                    "project_id": "proj-1",
                    "title": "A milestone",
                    "description": "x" * 60,
                },
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"milestone:create"})),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["project_id"] == "proj-1"
    created_events = [e for e in captured if e["event_type"] == "milestone.created"]
    assert len(created_events) == 1
    assert created_events[0]["trace"]["mcp_client"] == "fulcrum"


def test_milestone_create_refuses_an_unknown_project(bootstrapped_home):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_milestone_create",
                "arguments": {
                    "project_id": "proj-does-not-exist",
                    "title": "m",
                    "description": "x" * 60,
                },
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"milestone:create"})),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is False
    assert "Project not found" in payload["error"]


# ── ds_project_create: idempotency ───────────────────────────────────────────


def test_project_create_is_idempotent_on_the_same_project_path(bootstrapped_home, tmp_path):
    args = {"name": "New Project", "project_path": str(tmp_path)}
    identity = auth.Identity(name="fulcrum", capabilities=frozenset({"project:create"}))
    first = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ds_project_create", "arguments": args},
        },
        dream_studio_home=bootstrapped_home,
        identity=identity,
    )
    second = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "ds_project_create", "arguments": args},
        },
        dream_studio_home=bootstrapped_home,
        identity=identity,
    )
    first_payload = json.loads(first["result"]["content"][0]["text"])
    second_payload = json.loads(second["result"]["content"][0]["text"])
    assert second_payload["project_id"] == first_payload["project_id"]
    assert second_payload.get("idempotent") is True


# ── ds_work_order_start (capability-gated) ──────────────────────────────────
#
# start_work_order's own behavior (brief checks, phase transitions, sequence/
# structure guards) is exercised for real in tests/unit/test_work_order_start.py --
# these are about the MCP wiring around it.


def test_work_order_start_denies_an_identity_without_the_capability(bootstrapped_home):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ds_work_order_start", "arguments": {"work_order_id": "wo-real"}},
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="reader-only", capabilities=frozenset({"verified_run:read"})),
    )
    assert resp["error"]["code"] == -32001


def test_work_order_start_succeeds_on_a_resume_and_attributes_the_emitted_event(
    bootstrapped_home, monkeypatch
):
    """wo-real is already in_progress -- start_work_order treats this as a resume
    (status does not move, the rest of the sequence still runs), the cheapest real
    end-to-end path with no extra fixture for a brief-less UI work order."""
    captured = []
    import spool.writer as _writer

    monkeypatch.setattr(
        _writer, "write_event", lambda envelope, root=None: captured.append(envelope)
    )
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ds_work_order_start", "arguments": {"work_order_id": "wo-real"}},
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"work_order:start"})),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is True
    started_events = [e for e in captured if e["event_type"] == "work_order.started"]
    assert len(started_events) == 1
    assert started_events[0]["trace"]["mcp_client"] == "fulcrum"


def test_work_order_start_threads_its_arguments_through(bootstrapped_home, monkeypatch):
    """A kwarg-spy, not an outcome check -- proves the MCP tool actually forwards
    accept_no_brief/in_sequence/accept_structure rather than silently dropping them."""
    import core.work_orders.start as start_mod

    captured_kwargs = {}

    def _fake_start(**kwargs):
        captured_kwargs.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(start_mod, "start_work_order", _fake_start)

    handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_start",
                "arguments": {
                    "work_order_id": "wo-real",
                    "accept_no_brief": True,
                    "in_sequence": True,
                    "accept_structure": "fewer than 2 tasks, reviewed and accepted",
                },
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"work_order:start"})),
    )
    assert captured_kwargs["accept_no_brief"] is True
    assert captured_kwargs["in_sequence"] is True
    assert captured_kwargs["accept_structure"] == "fewer than 2 tasks, reviewed and accepted"
    assert captured_kwargs["actor"] == "fulcrum"


# ── ds_work_order_create (capability-gated) ─────────────────────────────────


def test_board_change_requires_its_own_capability(bootstrapped_home):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_board_mutate",
                "arguments": {
                    "project_id": "p1",
                    "work_order_id": "wo-real",
                    "action": "set_order",
                    "expected_status": "in_progress",
                    "expected_updated_at": "stale",
                    "request_id": "mcp-denied",
                    "value": "4",
                },
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="reader", capabilities=frozenset()),
    )
    assert resp["error"]["code"] == -32001


def test_board_change_mcp_forwards_authenticated_caller(bootstrapped_home, monkeypatch):
    import core.work_orders.board_changes as board_mod

    received = {}

    def record(**kwargs):
        received.update(kwargs)
        return {"ok": True, "request_id": kwargs["request_id"]}

    monkeypatch.setattr(board_mod, "board_change", record)
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_board_mutate",
                "arguments": {
                    "project_id": "p1",
                    "work_order_id": "wo-real",
                    "action": "set_order",
                    "expected_status": "in_progress",
                    "expected_updated_at": "version-1",
                    "request_id": "mcp-1",
                    "value": "4",
                },
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(
            name="dream-command", capabilities=frozenset({"work_order:board_change"})
        ),
    )
    assert resp["result"]["isError"] is False
    assert received["caller"] == "dream-command"
    assert received["expected_updated_at"] == "version-1"
    assert received["value"] == "4"


# ── ds_work_order_create (capability-gated) ─────────────────────────────────


@pytest.fixture
def bootstrapped_home_with_milestone(bootstrapped_home):
    import sqlite3

    from core.installed_runtime import resolve_installed_runtime_paths

    db_path = resolve_installed_runtime_paths(dream_studio_home=bootstrapped_home).sqlite_path
    now = "2026-01-01T00:00:00+00:00"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, "
        "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("ms-real", "proj-1", "m", "d", "pending", now, now),
    )
    conn.commit()
    conn.close()
    return bootstrapped_home


def test_work_order_create_denies_an_identity_without_the_capability(
    bootstrapped_home_with_milestone,
):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_create",
                "arguments": {
                    "project_id": "proj-1",
                    "milestone_id": "ms-real",
                    "title": "t",
                    "description": "x" * 70,
                },
            },
        },
        dream_studio_home=bootstrapped_home_with_milestone,
        identity=auth.Identity(name="reader-only", capabilities=frozenset({"verified_run:read"})),
    )
    assert resp["error"]["code"] == -32001


def test_work_order_create_succeeds_and_attributes_the_emitted_event(
    bootstrapped_home_with_milestone, monkeypatch
):
    captured = []
    import spool.writer as _writer

    monkeypatch.setattr(
        _writer, "write_event", lambda envelope, root=None: captured.append(envelope)
    )
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_create",
                "arguments": {
                    "project_id": "proj-1",
                    "milestone_id": "ms-real",
                    "title": "A new work order",
                    "description": "x" * 70,
                },
            },
        },
        dream_studio_home=bootstrapped_home_with_milestone,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"work_order:create"})),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["status"] == "created"
    created_events = [e for e in captured if e["event_type"] == "work_order.created"]
    assert len(created_events) == 1
    assert created_events[0]["trace"]["mcp_client"] == "fulcrum"


def test_work_order_create_refuses_an_unknown_milestone(bootstrapped_home):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_create",
                "arguments": {
                    "project_id": "proj-1",
                    "milestone_id": "ms-does-not-exist",
                    "title": "t",
                    "description": "x" * 70,
                },
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"work_order:create"})),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is False
    assert "Milestone not found" in payload["error"]


# ── ds_work_order_add_task (capability-gated) ───────────────────────────────


def test_work_order_add_task_denies_an_identity_without_the_capability(bootstrapped_home):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_add_task",
                "arguments": {
                    "work_order_id": "wo-real",
                    "title": "t",
                    "acceptance_criteria": "TEST-CHECK: tests/unit/test_x.py::test_y",
                },
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="reader-only", capabilities=frozenset({"verified_run:read"})),
    )
    assert resp["error"]["code"] == -32001


def test_work_order_add_task_succeeds_and_attributes_the_emitted_event(
    bootstrapped_home, monkeypatch
):
    # A TEST-CHECK file is looked for in the work order's own project, so the project the
    # fixture registered has to hold it -- it used to pass only because the process's
    # working directory happened to be a checkout that held this very file.
    checked = bootstrapped_home.parent / "project" / "tests" / "unit" / "integrations"
    checked.mkdir(parents=True)
    (checked / "test_mcp_server.py").write_text(
        "def test_placeholder():\n    pass\n", encoding="utf-8"
    )
    captured = []
    import spool.writer as _writer

    monkeypatch.setattr(
        _writer, "write_event", lambda envelope, root=None: captured.append(envelope)
    )
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_add_task",
                "arguments": {
                    "work_order_id": "wo-real",
                    "title": "A new task",
                    "acceptance_criteria": (
                        "TEST-CHECK: tests/unit/integrations/test_mcp_server.py::test_placeholder"
                    ),
                },
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"work_order:add_task"})),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["status"] == "pending"
    created_events = [e for e in captured if e["event_type"] == "task.created"]
    assert len(created_events) == 1
    assert created_events[0]["trace"]["mcp_client"] == "fulcrum"


def test_work_order_add_task_refuses_a_task_nobody_can_check(bootstrapped_home):
    """The same admission the CLI's own `ds work-order add-task` runs -- not a thinner
    MCP-only gate. Without acceptance_criteria or why, the criterion check refuses it."""
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_add_task",
                "arguments": {"work_order_id": "wo-real", "title": "A task nobody can check"},
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"work_order:add_task"})),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is False
    assert "refused to file this task" in payload["error"]


def test_work_order_add_task_accepts_a_declared_reason_in_place_of_a_criterion(bootstrapped_home):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_add_task",
                "arguments": {
                    "work_order_id": "wo-real",
                    "title": "Operator attests the thing",
                    "why": "No computation can establish that a person accepted a risk.",
                },
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"work_order:add_task"})),
    )
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is True


# ── ds_gate_check (read-only: the NON-EXECUTING close-gate preview) ─────────


class _GateCheckForbidden(BaseException):
    """A BaseException so the `except Exception` around a TEST-CHECK or the event emitter
    cannot swallow the call and turn a start-a-subprocess into silence."""


def _call_gate_check(home, work_order_id="wo-real", identity=None):
    return handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ds_gate_check", "arguments": {"work_order_id": work_order_id}},
        },
        dream_studio_home=home,
        identity=identity,
    )


def _set_task_criteria(home, criteria):
    import sqlite3

    from core.installed_runtime import resolve_installed_runtime_paths

    db_path = resolve_installed_runtime_paths(dream_studio_home=home).sqlite_path
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE business_tasks SET acceptance_criteria = ?", (criteria,))
    conn.commit()
    conn.close()


def test_gate_check_is_registered_as_a_read_tool():
    tool = TOOLS_BY_NAME["ds_gate_check"]
    assert tool.required_capability is None
    assert tool.input_schema["required"] == ["work_order_id"]


def test_gate_check_is_open_to_a_read_only_client(bootstrapped_home_with_task):
    """A client holding no capability at all can call it: that is what required_capability
    =None means, and it is why the tool may not execute anything."""
    reader = auth.Identity(name="gateway", capabilities=frozenset())
    resp = _call_gate_check(bootstrapped_home_with_task, identity=reader)
    assert resp["result"]["isError"] is False, resp
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is True and payload["checks_run"] is False
    assert {g["status"] for g in payload["gates"]} <= {"pass", "fail", "not_run"}


def test_gate_check_reports_what_it_did_not_run_and_never_as_passed(bootstrapped_home_with_task):
    _set_task_criteria(
        bootstrapped_home_with_task,
        "TEST-CHECK: tests/unit/test_x.py::test_y\nSQL-CHECK: SELECT 1 WHERE 1\n",
    )
    payload = json.loads(
        _call_gate_check(bootstrapped_home_with_task)["result"]["content"][0]["text"]
    )
    ac = next(g for g in payload["gates"] if g["gate"] == "executable_ac")
    assert ac["status"] == "not_run" and ac["failures"] == []
    assert "TEST-CHECK" in ac["not_run"][0] and "SQL-CHECK" in ac["not_run"][0]
    assert "executable_ac" in payload["gates_not_run"]
    # Not-run is not a pass: a caller reading only the boolean is not told it passed.
    assert payload["gates_pass"] is False and payload["overall"] != "pass"


def test_gate_check_starts_no_subprocess_makes_no_request_and_writes_no_event(
    bootstrapped_home_with_task, monkeypatch
):
    """Through the MCP layer, with every way out of the process made to raise."""
    import os
    import subprocess

    import emitters.shared.spool_writer as spool_writer_mod
    import spool.writer as spool_mod
    import starlette.testclient as testclient_mod

    calls = []

    def boom(name):
        def spy(*args, **kwargs):
            calls.append(name)
            raise _GateCheckForbidden(name)

        return spy

    for attr in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, attr, boom(f"subprocess.{attr}"))
    monkeypatch.setattr(os, "system", boom("os.system"))
    monkeypatch.setattr(testclient_mod.TestClient, "__init__", boom("TestClient"))
    monkeypatch.setattr(spool_writer_mod, "write_envelopes", boom("write_envelopes"))
    monkeypatch.setattr(spool_mod, "write_event", boom("write_event"))

    _set_task_criteria(
        bootstrapped_home_with_task,
        "SQL-CHECK: SELECT 1 WHERE 1\n" "TEST-CHECK: tests/unit/test_x.py::test_y\n",
    )
    resp = _call_gate_check(bootstrapped_home_with_task)
    assert resp["result"]["isError"] is False, resp
    assert calls == []


def test_gate_check_refuses_an_id_that_names_no_work_order(bootstrapped_home):
    resp = _call_gate_check(bootstrapped_home, work_order_id="wo-does-not-exist")
    assert resp["result"]["isError"] is True
    assert "not found" in resp["result"]["content"][0]["text"]


def test_gate_check_calls_only_the_non_executing_form(bootstrapped_home, monkeypatch):
    """Spies on the call itself, so the proof is not an inference from what was observed."""
    import core.work_orders.close_main as close_main_mod

    captured = {}

    def _fake(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "gates": []}

    monkeypatch.setattr(close_main_mod, "check_close_gates", _fake)
    _call_gate_check(bootstrapped_home)
    assert captured["run_checks"] is False
    # The server has no project directory, and says so rather than guessing one.
    assert captured["read_planning_dir"] is False
    assert "planning_root" not in captured


#: The disk-only gates, one work order each plus one carrying all five. Each has the file that
#: satisfies it, planted where the CLI -- run from the project -- would find it.
_DISK_GATE_CASES = {
    "w_spec_approved_ok": (("t_spec", "spec_approved", None), {"spec.md": "# spec\n"}),
    "w_design_critique_ok": (
        ("t_critique", None, "design_critique"),
        {"design-critique.md": "Score: 4/5\n"},
    ),
    "w_game_validate_ok": (("t_game", None, "game_validate"), {"game-validate.md": "ok\n"}),
    "w_anti_slop_passed_ok": (
        ("t_slop", None, "anti_slop_passed"),
        {"lint-results.md": "PASSED\n"},
    ),
    "w_independent_review_passed_ok": (
        ("t_irp", None, "independent_review_passed"),
        {"independent-review.md": "VERDICT: PASS\n"},
    ),
    "w_ALL_ok": (
        (
            "t_all",
            "spec_approved|game_validate",
            "design_critique|anti_slop_passed|independent_review_passed",
        ),
        {
            "spec.md": "# spec\n",
            "game-validate.md": "ok\n",
            "design-critique.md": "Score: 4/5\n",
            "lint-results.md": "PASSED\n",
            "independent-review.md": "VERDICT: PASS\n",
        },
    ),
}
_DISK_GATE_NAMES = {
    "spec_approved",
    "game_validate",
    "design_critique",
    "anti_slop_passed",
    "independent_review_passed",
}


@pytest.fixture
def disk_gate_home(bootstrapped_home, tmp_path, monkeypatch):
    """The six work orders, with their files under `<cwd>/.planning`, and cwd set there: the
    directory a CLI run from the project would read, and the one the old handler did not."""
    import sqlite3

    from core.installed_runtime import resolve_installed_runtime_paths

    db_path = resolve_installed_runtime_paths(dream_studio_home=bootstrapped_home).sqlite_path
    conn = sqlite3.connect(str(db_path))
    for wo_id, ((type_id, pre, post), files) in _DISK_GATE_CASES.items():
        conn.execute(
            "INSERT INTO business_work_order_types (type_id, label, pre_build_gate,"
            " build_executor, post_build_gate) VALUES (?, ?, ?, 'x', ?)",
            (type_id, type_id, pre, post),
        )
        conn.execute(
            "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
            " description, status, work_order_type, created_at, updated_at)"
            " VALUES (?, 'proj-1', NULL, 't', 'd', 'pushed', ?, '2020-01-01', '2020-01-01')",
            (wo_id, type_id),
        )
        wo_dir = tmp_path / "project" / ".planning" / "work-orders" / wo_id
        wo_dir.mkdir(parents=True)
        for name, text in files.items():
            (wo_dir / name).write_text(text, encoding="utf-8")
    conn.commit()
    conn.close()
    monkeypatch.chdir(tmp_path / "project")
    return bootstrapped_home


@pytest.mark.parametrize("wo_id", sorted(_DISK_GATE_CASES))
def test_gate_check_never_fails_a_disk_gate_it_could_not_look_for(disk_gate_home, wo_id):
    """The work order PASSES with the right planning directory (its files are in cwd's
    `.planning`, which is what the CLI reads). Over MCP the server has no such directory, so
    each of its disk gates is not_run. FAIL would be a false answer, as wrong as a false pass."""
    payload = json.loads(
        _call_gate_check(disk_gate_home, work_order_id=wo_id)["result"]["content"][0]["text"]
    )
    disk = [g for g in payload["gates"] if g["gate"] in _DISK_GATE_NAMES]
    assert disk
    for gate in disk:
        assert gate["status"] == "not_run", gate
        assert gate["failures"] == []
        assert "project directory" in " ".join(gate["not_run"])
    assert not [f for f in payload["gate_failures"] if f.split(":")[0] in _DISK_GATE_NAMES]


def test_the_same_work_orders_pass_through_the_cli_form(disk_gate_home):
    """The other half of the claim: with the directory readable (the CLI's cwd), these are
    passes -- so a FAIL over MCP would have been wrong, not merely different."""
    from core.work_orders.close_main import check_close_gates

    for wo_id in _DISK_GATE_CASES:
        result = check_close_gates(
            work_order_id=wo_id,
            source_root=disk_gate_home,
            dream_studio_home=disk_gate_home,
            run_checks=False,
        )
        disk = [g for g in result["gates"] if g["gate"] in _DISK_GATE_NAMES]
        assert disk and all(g["status"] == "pass" for g in disk), (wo_id, disk)


def test_gate_check_evaluates_no_authored_query(bootstrapped_home_with_task, monkeypatch):
    """A SQL-CHECK is text written by whoever held work_order:add_task. The preview is open to
    every client, so it must not be a way for a read-only one to run it."""
    import core.work_orders.verify_executor as vx

    called = []
    monkeypatch.setattr(vx, "_run_one_sql_check", lambda *a, **k: called.append(a) or {})
    _set_task_criteria(
        bootstrapped_home_with_task,
        "SQL-CHECK: SELECT 1 WHERE substr((SELECT name FROM business_projects), 1, 1) = 'p'\n",
    )
    payload = json.loads(
        _call_gate_check(bootstrapped_home_with_task)["result"]["content"][0]["text"]
    )
    assert called == []
    ac = next(g for g in payload["gates"] if g["gate"] == "executable_ac")
    assert ac["status"] == "not_run" and "SQL-CHECK" in ac["not_run"][0]


def test_gate_check_opens_the_authority_read_only(bootstrapped_home_with_task, monkeypatch):
    import sqlite3

    opens = []
    real = sqlite3.connect

    def spy(database, *a, **k):
        opens.append(str(database))
        return real(database, *a, **k)

    monkeypatch.setattr(sqlite3, "connect", spy)
    resp = _call_gate_check(bootstrapped_home_with_task)
    monkeypatch.setattr(sqlite3, "connect", real)
    assert resp["result"]["isError"] is False, resp
    authority = [o for o in opens if "studio.db" in o]
    assert authority and all("mode=ro" in o for o in authority), authority


# ── the guard: nothing under integrations/mcp reaches an executing function ──

#: Every function that runs a check, evaluates an authored query, starts a subprocess for a
#: gate, or writes a validation event. `check_close_gates` is handled separately: it is allowed
#: only as a call that passes run_checks=False literally.
_EXECUTING_NAMES = frozenset(
    {
        "run_gate_check",
        "_run_ac_gate",
        "_evaluate_gates",
        "run_executable_checks",
        "_run_one_test_check",
        "_run_one_sql_check",
        "_emit_validation_result_event",
        "_check_originating_symptom",
        "symptom_check_detail",
        "closability",
    }
)


def _executing_reaches(source: str) -> tuple[list[str], int]:
    """``(problems, checked_calls)`` for one module's source.

    Resolves what a rename could hide: ``from m import f as g`` is flagged at the import (the
    name is on the import line whatever it is called afterwards), ``m.f`` and
    ``import m as x; x.f`` are flagged by attribute name, ``getattr(m, "f")`` by the string,
    and ``cg = check_close_gates`` or ``partial(check_close_gates)`` because a reference to it
    anywhere but as the callee of a checked call is not a call this guard has looked at.
    """
    import ast

    tree = ast.parse(source)
    problems: list[str] = []
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _EXECUTING_NAMES:
                    problems.append(f"line {node.lineno}: imports {alias.name}")
                if alias.name == "check_close_gates" and alias.asname:
                    aliases[alias.asname] = "check_close_gates"

    def real(node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return node.attr
        return None

    checked_callees: set[int] = set()
    checked = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and real(node.func) == "check_close_gates":
            checked += 1
            kw = {k.arg: k.value for k in node.keywords}
            literal_false = isinstance(kw.get("run_checks"), ast.Constant) and (
                kw["run_checks"].value is False
            )
            if literal_false:
                checked_callees.add(id(node.func))
            else:
                problems.append(f"line {node.lineno}: check_close_gates without run_checks=False")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Name, ast.Attribute)):
            name = real(node)
            if name in _EXECUTING_NAMES:
                problems.append(f"line {node.lineno}: references {name}")
            elif name == "check_close_gates" and id(node) not in checked_callees:
                problems.append(
                    f"line {node.lineno}: check_close_gates used outside a checked call"
                )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in _EXECUTING_NAMES or node.value == "check_close_gates":
                problems.append(f"line {node.lineno}: names {node.value!r} as a string")
    return problems, checked


def test_no_mcp_module_reaches_the_executing_preview():
    """Standing guard over every module under integrations/mcp. The executing form stays
    CLI-only until a capability is designed for it, and adding one is a deliberate edit that
    has to change this test."""
    from pathlib import Path

    mcp_dir = Path(__file__).resolve().parents[3] / "integrations" / "mcp"
    total = 0
    for path in sorted(mcp_dir.glob("*.py")):
        problems, checked = _executing_reaches(path.read_text(encoding="utf-8"))
        assert problems == [], f"{path.name}: {problems}"
        total += checked
    assert total >= 1, "ds_gate_check no longer calls check_close_gates at all"


_GOOD = "from m import check_close_gates\ncheck_close_gates(work_order_id='x', run_checks=False)\n"


def test_the_guard_accepts_the_one_call_it_allows():
    assert _executing_reaches(_GOOD) == ([], 1)
    aliased = "from m import check_close_gates as cg\ncg(run_checks=False)\n"
    assert _executing_reaches(aliased) == ([], 1)


@pytest.mark.parametrize(
    "mutant",
    [
        # the call itself, however it is spelled
        "from m import check_close_gates\ncheck_close_gates(work_order_id='x')\n",
        "from m import check_close_gates\ncheck_close_gates(run_checks=True)\n",
        "from m import check_close_gates\nflag = False\ncheck_close_gates(run_checks=flag)\n",
        "from m import check_close_gates as cg\ncg(work_order_id='x')\n",
        "import m\nm.check_close_gates(work_order_id='x')\n",
        "from m import check_close_gates\ncg = check_close_gates\ncg(run_checks=False)\n",
        "from m import check_close_gates\nimport functools\nfunctools.partial(check_close_gates)\n",
        # the functions that execute, reached directly, under an alias, or by name
        "from m import run_gate_check\n",
        "from m import run_gate_check as rgc\nrgc()\n",
        "from m import _run_ac_gate as quiet\n",
        "import m as x\nx._run_ac_gate()\n",
        "import m\nm.run_executable_checks([], None)\n",
        "import m\ngetattr(m, '_run_one_test_check')\n",
        "import importlib\nimportlib.import_module('m')._run_one_sql_check\n",
        "from m import closability\nclosability()\n",
        "import m\nm.symptom_check_detail('s', None)\n",
    ],
)
def test_the_guard_catches_a_mutant(mutant):
    problems, _ = _executing_reaches(mutant)
    assert problems, f"the guard missed:\n{mutant}"


# ── ds_work_order_close (capability-gated) ──────────────────────────────────


def test_work_order_close_denies_an_identity_without_the_capability(bootstrapped_home):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ds_work_order_close", "arguments": {"work_order_id": "wo-real"}},
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="reader-only", capabilities=frozenset({"verified_run:read"})),
    )
    assert resp["error"]["code"] == -32001


def test_work_order_close_refuses_from_the_wrong_phase(bootstrapped_home):
    """close_work_order's own phase check runs before force/skip_verify are even
    consulted (force waives gate CONTENT, never the pushed/ci_issues phase
    requirement) -- so this proves the refusal path works end to end over MCP, not
    that force is hardcoded false. See
    test_work_order_close_is_never_passed_force_or_skip_verify for that proof
    directly, against the handler's own call to close_work_order."""
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ds_work_order_close", "arguments": {"work_order_id": "wo-real"}},
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"work_order:close"})),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is False
    # fixture's work order is "in_progress" -- closed only reaches from pushed/ci_issues.
    assert payload.get("phase_refused") is True


def test_work_order_close_is_never_passed_force_or_skip_verify(bootstrapped_home, monkeypatch):
    """Direct proof the handler hardcodes both to False, not just an assertion on one
    observable outcome -- spies on close_work_order's own call signature."""
    import core.work_orders.close_main as close_main_mod

    captured_kwargs = {}

    def _fake_close(**kwargs):
        captured_kwargs.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(close_main_mod, "close_work_order", _fake_close)

    handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ds_work_order_close", "arguments": {"work_order_id": "wo-real"}},
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"work_order:close"})),
    )
    assert captured_kwargs["force"] is False
    assert captured_kwargs["skip_verify"] is False


# ── ds_work_order_advance (capability-gated) ────────────────────────────────


def test_work_order_advance_denies_an_identity_without_the_capability(bootstrapped_home):
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_advance",
                "arguments": {"work_order_id": "wo-real", "to": "in_review"},
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="reader-only", capabilities=frozenset({"verified_run:read"})),
    )
    assert resp["error"]["code"] == -32001


def test_work_order_advance_succeeds_and_attributes_the_emitted_event(
    bootstrapped_home, monkeypatch
):
    captured = []
    import spool.writer as _writer

    monkeypatch.setattr(
        _writer, "write_event", lambda envelope, root=None: captured.append(envelope)
    )
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_advance",
                "arguments": {"work_order_id": "wo-real", "to": "in_review", "note": "handing off"},
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"work_order:advance"})),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["status"] == "in_review"
    events = [e for e in captured if e["event_type"] == "work_order.review_requested"]
    assert len(events) == 1
    assert events[0]["trace"]["mcp_client"] == "fulcrum"


def test_work_order_advance_refuses_an_out_of_order_move(bootstrapped_home):
    """The fixture's work order is "in_progress" -- phases run in order, so jumping
    straight to "pushed" (skipping "in_review") must be refused, not silently honored."""
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ds_work_order_advance",
                "arguments": {"work_order_id": "wo-real", "to": "pushed"},
            },
        },
        dream_studio_home=bootstrapped_home,
        identity=auth.Identity(name="fulcrum", capabilities=frozenset({"work_order:advance"})),
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is False
    assert "cannot move to pushed" in payload["error"]


# ── auth ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def mcp_home(tmp_path):
    return tmp_path / "ds_home"


def test_ensure_token_creates_and_persists(mcp_home):
    token, created = auth.ensure_token(dream_studio_home=mcp_home)
    assert created is True
    assert len(token) > 20
    again, created_again = auth.ensure_token(dream_studio_home=mcp_home)
    assert created_again is False
    assert again == token


def test_rotate_token_changes_the_value(mcp_home):
    first, _ = auth.ensure_token(dream_studio_home=mcp_home)
    second = auth.rotate_token(dream_studio_home=mcp_home)
    assert second != first
    assert auth.read_token(dream_studio_home=mcp_home) == second


def test_authenticate_accepts_the_current_root_token(mcp_home):
    token, _ = auth.ensure_token(dream_studio_home=mcp_home)
    identity = auth.authenticate(f"Bearer {token}", dream_studio_home=mcp_home)
    assert identity == auth.Identity(name="operator", capabilities=None)


def test_authenticate_rejects_wrong_or_missing_token(mcp_home):
    auth.ensure_token(dream_studio_home=mcp_home)
    assert auth.authenticate("Bearer wrong", dream_studio_home=mcp_home) is None
    assert auth.authenticate(None, dream_studio_home=mcp_home) is None
    assert auth.authenticate("not-even-bearer-shaped", dream_studio_home=mcp_home) is None


def test_authenticate_rejects_when_no_token_was_ever_generated(mcp_home):
    assert auth.authenticate("Bearer anything", dream_studio_home=mcp_home) is None


def test_token_file_has_restrictive_permissions_on_posix(mcp_home):
    import stat
    import sys

    token, _ = auth.ensure_token(dream_studio_home=mcp_home)
    path = mcp_home / "state" / "mcp-token.json"
    assert path.is_file()
    if sys.platform != "win32":
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == 0o600, f"token file mode is {oct(mode)}, expected 0o600"


# ── named, capability-scoped clients ────────────────────────────────────────


def test_add_client_round_trips_through_authenticate(mcp_home):
    token = auth.add_client(
        "fulcrum", capabilities=["work_order:task_mutate"], dream_studio_home=mcp_home
    )
    identity = auth.authenticate(f"Bearer {token}", dream_studio_home=mcp_home)
    assert identity == auth.Identity(
        name="fulcrum", capabilities=frozenset({"work_order:task_mutate"})
    )


def test_add_client_rejects_an_unknown_capability(mcp_home):
    with pytest.raises(ValueError, match="unknown capability"):
        auth.add_client("x", capabilities=["not:a:real:capability"], dream_studio_home=mcp_home)


def test_add_client_with_no_capabilities_is_a_read_only_client(mcp_home):
    token = auth.add_client("x", capabilities=[], dream_studio_home=mcp_home)
    identity = auth.authenticate(f"Bearer {token}", dream_studio_home=mcp_home)
    assert identity is not None and identity.capabilities == frozenset()


def test_add_client_refuses_a_duplicate_name(mcp_home):
    auth.add_client("x", capabilities=["verified_run:read"], dream_studio_home=mcp_home)
    with pytest.raises(ValueError, match="already exists"):
        auth.add_client("x", capabilities=["verified_run:read"], dream_studio_home=mcp_home)


def test_list_clients_never_exposes_the_token_hash(mcp_home):
    auth.add_client("x", capabilities=["verified_run:read"], dream_studio_home=mcp_home)
    clients = auth.list_clients(dream_studio_home=mcp_home)
    assert clients["x"]["capabilities"] == ["verified_run:read"]
    assert "token_hash" not in clients["x"]


def test_revoke_client_removes_access(mcp_home):
    token = auth.add_client("x", capabilities=["verified_run:read"], dream_studio_home=mcp_home)
    auth.revoke_client("x", dream_studio_home=mcp_home)
    assert auth.authenticate(f"Bearer {token}", dream_studio_home=mcp_home) is None
    assert "x" not in auth.list_clients(dream_studio_home=mcp_home)


def test_revoke_client_raises_on_an_unknown_name(mcp_home):
    with pytest.raises(ValueError, match="no such client"):
        auth.revoke_client("does-not-exist", dream_studio_home=mcp_home)


def test_rotate_client_issues_a_new_token_same_capabilities(mcp_home):
    old_token = auth.add_client("x", capabilities=["verified_run:read"], dream_studio_home=mcp_home)
    new_token = auth.rotate_client("x", dream_studio_home=mcp_home)
    assert new_token != old_token
    assert auth.authenticate(f"Bearer {old_token}", dream_studio_home=mcp_home) is None
    identity = auth.authenticate(f"Bearer {new_token}", dream_studio_home=mcp_home)
    assert identity == auth.Identity(name="x", capabilities=frozenset({"verified_run:read"}))


def test_rotate_client_raises_on_an_unknown_name(mcp_home):
    with pytest.raises(ValueError, match="no such client"):
        auth.rotate_client("does-not-exist", dream_studio_home=mcp_home)


def test_rotate_token_does_not_wipe_provisioned_clients(mcp_home):
    """The bug the pressure-test caught: rotate_token used to overwrite the whole
    file with a fresh two-key dict, silently deleting every client. Guards the fix,
    not just the current behavior -- see rotate_token's own docstring."""
    client_token = auth.add_client(
        "x", capabilities=["verified_run:read"], dream_studio_home=mcp_home
    )
    auth.rotate_token(dream_studio_home=mcp_home)
    identity = auth.authenticate(f"Bearer {client_token}", dream_studio_home=mcp_home)
    assert identity == auth.Identity(name="x", capabilities=frozenset({"verified_run:read"}))


def test_ensure_token_does_not_wipe_provisioned_clients(mcp_home):
    auth.add_client("x", capabilities=["verified_run:read"], dream_studio_home=mcp_home)
    auth.ensure_token(dream_studio_home=mcp_home)  # a no-op write path (token exists)
    assert "x" in auth.list_clients(dream_studio_home=mcp_home)


def test_a_v1_token_file_with_no_clients_key_loads_cleanly(mcp_home):
    """An existing installed user's token file predates the clients key entirely."""
    import json as _json

    mcp_home.joinpath("state").mkdir(parents=True)
    (mcp_home / "state" / "mcp-token.json").write_text(
        _json.dumps({"schema_version": 1, "token": "legacy-token-value"}), encoding="utf-8"
    )
    identity = auth.authenticate("Bearer legacy-token-value", dream_studio_home=mcp_home)
    assert identity == auth.Identity(name="operator", capabilities=None)
    assert auth.list_clients(dream_studio_home=mcp_home) == {}


# ── capability enforcement in the JSON-RPC layer ────────────────────────────


def _fake_capability_gated_tool(name="ds_fake_mutation", capability="project:create"):
    from integrations.mcp.tools import Tool

    return Tool(
        name=name,
        description="test-only",
        input_schema={"type": "object", "additionalProperties": False, "properties": {}},
        handler=lambda ctx, /, **kwargs: {"called_with": sorted(kwargs)},
        required_capability=capability,
    )


def test_capability_gated_tool_denies_an_identity_without_it(monkeypatch):
    from integrations.mcp import server as server_mod

    tool = _fake_capability_gated_tool()
    monkeypatch.setitem(server_mod.TOOLS_BY_NAME, tool.name, tool)
    identity = auth.Identity(name="x", capabilities=frozenset({"verified_run:read"}))
    resp = handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool.name}},
        identity=identity,
    )
    assert resp["error"]["code"] == -32001
    assert "project:create" in resp["error"]["message"]


def test_capability_gated_tool_allows_an_identity_with_it(monkeypatch):
    from integrations.mcp import server as server_mod

    tool = _fake_capability_gated_tool()
    monkeypatch.setitem(server_mod.TOOLS_BY_NAME, tool.name, tool)
    identity = auth.Identity(name="x", capabilities=frozenset({"project:create"}))
    resp = handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool.name}},
        identity=identity,
    )
    assert resp["result"]["isError"] is False


def test_capability_gated_tool_allows_the_root_identity(monkeypatch):
    from integrations.mcp import server as server_mod

    tool = _fake_capability_gated_tool()
    monkeypatch.setitem(server_mod.TOOLS_BY_NAME, tool.name, tool)
    identity = auth.Identity(name="operator", capabilities=None)
    resp = handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool.name}},
        identity=identity,
    )
    assert resp["result"]["isError"] is False


def test_capability_gated_tool_denies_a_missing_identity_rather_than_defaulting_open(monkeypatch):
    """identity=None (a direct/internal call with no auth attached) must fail closed
    on a capability-gated tool, not be treated as trusted."""
    from integrations.mcp import server as server_mod

    tool = _fake_capability_gated_tool()
    monkeypatch.setitem(server_mod.TOOLS_BY_NAME, tool.name, tool)
    resp = handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool.name}}
    )
    assert resp["error"]["code"] == -32001


def test_every_declared_capability_is_a_known_one():
    """A typo in a future Tool(required_capability=...) would silently create an
    unenforceable gate -- KNOWN_CAPABILITIES is the one place that string is allowed
    to come from."""
    for tool in TOOLS:
        if tool.required_capability is not None:
            assert tool.required_capability in auth.KNOWN_CAPABILITIES


_CONTRACT = Path(__file__).resolve().parents[3] / "docs" / "contracts" / "mcp-server-contract.md"


def _contract_table_tools(text: str, heading: str) -> dict[str, str | None]:
    """The first markdown table under `### <heading>`: tool name -> capability (None if the
    table has a single column)."""
    section = text.split(f"### {heading}", 1)[1].split("\n#", 1)[0]
    rows: dict[str, str | None] = {}
    for line in section.splitlines():
        cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
        if line.startswith("|") and cells[0].startswith("ds_"):
            rows[cells[0]] = cells[1] if len(cells) > 1 else None
    return rows


def test_contract_lists_exactly_the_registered_tools_and_their_mutability(monkeypatch):
    """The contract names every registered tool, in the table for its mutability, with the
    capability the registry declares, and states counts and a title that agree with that.
    The server was once described as read-only (title, CLI help, app description) while
    registering ten mutating tools; the contract and those strings now follow the registry."""
    text = _CONTRACT.read_text(encoding="utf-8")
    read = {t.name: None for t in TOOLS if t.required_capability is None}
    gated = {t.name: t.required_capability for t in TOOLS if t.required_capability is not None}

    assert _contract_table_tools(text, "Tool registry") == read
    assert _contract_table_tools(text, "Capability-gated tools") == gated

    stated = re.findall(r"(\d+) read tools and (\d+) mutating tools", text)
    assert stated and set(stated) == {(str(len(read)), str(len(gated)))}, stated

    # Nothing may call the whole server read-only while a tool mutates.
    assert gated, "this guard is moot only if the server really has no mutating tool"
    monkeypatch.setenv("COLUMNS", "500")  # argparse wraps help at the terminal width
    top = argparse.ArgumentParser(prog="ds")
    register(top.add_subparsers())
    mcp_help = " ".join(ln for ln in top.format_help().splitlines() if " mcp " in f" {ln} ")

    title = text.splitlines()[0].lower()
    app_description = build_app().description.lower()
    for surface in (title, app_description, mcp_help.lower()):
        assert "read-only" not in surface, surface


_INVARIANTS_HEADING = "Invariants"
# The number of invariants the contract states, pinned from both sides: deleting one (or every one)
# fails, and so does adding one, so the contract can neither lose a promise nor gain one without a
# reviewed change here. The server code names no numbered invariant to derive it from (its tools
# cite the contract, the contract does not enumerate them from the code), so this is the one
# committed copy of the number. Change it in the commit that adds or removes an invariant.
_INVARIANT_COUNT = 7
# A backtick fence's info string holds no backtick (CommonMark), so a column-0 "```code``` text"
# line is inline code, not a fence; a tilde fence's may hold anything.
_FENCE_OPEN = re.compile(r"^ {0,3}(?:(`{3,})(?=[^`]*$)|(~{3,}))")
# [0-9], not \d: a fullwidth or Arabic-Indic digit is body text to Markdown, never a list marker.
_STRICT_ITEM = re.compile(r"([0-9]+)\.[ \t]+(\S.*)")
_PLAIN_NUMBERED = re.compile(r"[ \t]+([0-9]+)\. +\S.*")
# An ATX heading: up to three spaces of indent, 1-6 hashes, optional closing hashes.
_ATX = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*")
_SETEXT_UNDERLINE = re.compile(r" {0,3}(?:=+|-+)[ \t]*")
_LIST_OR_QUOTE = re.compile(r"[-*+][ \t]|>")
# Any spelling of "this line is numbered": `8.`, `8)`, `8 )`, `(8)`, `**8**.`, `__8.__`, behind
# an indent, a `>` quote or a `-` bullet. A digit after the delimiter is a decimal (`3.5`).
_NUMBERED_LOOKING = re.compile(
    r"""^(?P<indent>[ \t]*)(?:>[ \t]*)*(?:[-*+][ \t]+)?
        (?:\((?P<paren>[0-9]+)\)|[*_~`]*(?P<num>[0-9]+)[*_~`]*[ \t]*[.)][*_~`]*(?![0-9]))""",
    re.VERBOSE,
)
_PLACEHOLDER_WORDS = frozenset({"todo", "tbd", "fixme", "xxx"})
_MIN_BODY_WORDS = 3


def _rendered_lines(lines: list[str]) -> list[tuple[str, bool]]:
    """(text, fenced) per line as Markdown would show it: fenced code (``` and ~~~) is kept
    verbatim and flagged; outside a fence every `<!-- ... -->` span, inline or across lines, is
    removed (its line may become blank), and a fence marker inside a comment is not a fence."""
    out: list[tuple[str, bool]] = []
    closer: re.Pattern | None = None
    in_comment = False
    for line in lines:
        if closer is not None:
            out.append((line, True))
            if closer.match(line):
                closer = None
            continue
        opened = None if in_comment else _FENCE_OPEN.match(line)
        if opened:
            mark = opened.group(1) or opened.group(2)
            closer = re.compile(rf"^ {{0,3}}{re.escape(mark[0])}{{{len(mark)},}}[ \t]*$")
            out.append((line, True))
            continue
        shown, rest = "", line
        while rest:
            if in_comment:
                end = rest.find("-->")
                if end < 0:
                    break
                rest, in_comment = rest[end + 3 :], False
            else:
                begin = rest.find("<!--")
                if begin < 0:
                    shown += rest
                    break
                shown, rest, in_comment = shown + rest[:begin], rest[begin + 4 :], True
        out.append((shown, False))
    assert closer is None, "an unclosed code fence hides every line after it from the parser"
    assert not in_comment, "an unclosed HTML comment hides every line after it from the parser"
    return out


def _atx_heading(line: str) -> tuple[int, str] | None:
    found = _ATX.fullmatch(line)
    return (len(found.group(1)), (found.group(2) or "").strip()) if found else None


def _section_end(shown: list[tuple[str, bool]], start: int) -> int:
    """Index of the first line that ends the section: an ATX heading of level 1 or 2, or the first
    line of a setext heading (a column-0 paragraph that is not itself a list item, quote or heading,
    underlined by `===` or `---`). A paragraph that starts at an item is that item's lazy
    continuation, and a `---` under it is a thematic break, so neither ends the section."""
    end = len(shown)
    for i in range(start, len(shown)):
        text, fenced = shown[i]
        if fenced:
            continue
        atx = _atx_heading(text)
        if atx and atx[0] <= 2:
            return min(end, i)
        if i > start and _SETEXT_UNDERLINE.fullmatch(text) and shown[i - 1][0].strip():
            first = i - 1
            while first - 1 >= start and shown[first - 1][0].strip() and not shown[first - 1][1]:
                first -= 1
            head = shown[first][0]
            if (
                not shown[first][1]
                and head == head.lstrip()
                and not _NUMBERED_LOOKING.match(head)
                and not _LIST_OR_QUOTE.match(head)
                and not _SETEXT_UNDERLINE.fullmatch(head)
                and _atx_heading(head) is None
            ):
                end = min(end, first)
    return end


def _contract_invariant_items(text: str) -> list[tuple[int, str]]:
    """Parse the `## Invariants` list into (number, body) pairs, or fail naming what it could not
    count. The parse is a small Markdown block parse over what a reader sees: fenced code (``` and
    ~~~) is body text, so a `## ` line or a numbered line inside a fence neither ends the section
    nor is counted; an HTML comment is not there at all, so a commented-out item is not counted and
    a heading inside a comment ends nothing; an item is a column-0 `N. text` (any run of spaces or
    tabs after the dot, ASCII digits only). The section starts at a level-2 ATX heading reading
    `Invariants` (up to three spaces of indent, optional closing hashes) and ends at the next ATX
    heading of level 1 or 2 or the next setext heading. A line that looks numbered in any
    other spelling (`8)`, `8 )`, `(8)`, `**8**.`, `__8.__`, `> 8.`, `- 8.`, a bare or empty `8.`,
    `8.text`) is an error when it is at column 0 or is the next number the list expects, never body
    text of the item above it. A bare `8.` with its body on an indented next line is also refused,
    although Markdown renders it as an item: it is indistinguishable from an emptied invariant, and
    the contract's own style is `N. text`. What it deliberately does not flag: an indented
    `N. text` that is not the next expected number (a year, a cross-reference, a nested list that
    starts at 1 and counts up), and an indented non-canonical spelling of any other number."""
    shown = _rendered_lines(text.splitlines())
    headings = [
        i
        for i, (ln, fenced) in enumerate(shown)
        if not fenced and _atx_heading(ln) == (2, _INVARIANTS_HEADING)
    ]
    assert headings, "the contract has no `## Invariants` heading"
    assert len(headings) == 1, "the contract has more than one `## Invariants` heading"
    start = headings[0] + 1
    end = _section_end(shown, start)
    items: list[list] = []
    malformed: list[str] = []
    nested_last = 0
    for i in range(start, end):
        line, fenced = shown[i]
        if fenced or not line.strip():
            if items:
                items[-1][1] += "\n" + line
            continue
        strict = _STRICT_ITEM.fullmatch(line)
        if strict:
            items.append([int(strict.group(1)), strict.group(2)])
            nested_last = 0
            continue
        looking = _NUMBERED_LOOKING.match(line)
        if looking:
            number = int(looking.group("paren") or looking.group("num"))
            expected = items[-1][0] + 1 if items else 1
            nested = _PLAIN_NUMBERED.fullmatch(line) is not None and number in (1, nested_last + 1)
            if nested:
                nested_last = number
            if not line[0].isspace() or (number == expected and not nested):
                malformed.append(line)
                continue
        if items:
            items[-1][1] += "\n" + line
    assert not malformed, f"numbered-looking lines that are not `N. text` items: {malformed}"
    return [(n, body) for n, body in items]


def _invariant_words(body: str) -> list[str]:
    """The words a reader can see: a token with no letter or digit in it (punctuation, a run of
    zero-width characters) is not a word."""
    return [w for w in body.split() if any(c.isalnum() for c in w)]


def _checked_contract_invariants(text: str) -> list[tuple[int, str]]:
    """Everything the contract's invariants list must satisfy: it parses, runs 1..N with no gap,
    repeat or swap, states exactly `_INVARIANT_COUNT` of them, and each says something. An empty
    body cannot be written as `N. text` (the item marker needs text after it), so `empty` means
    what a reader sees: no letter or digit (a zero-width space has none), or a placeholder, which
    is fewer than `_MIN_BODY_WORDS` visible words or a TODO/TBD/FIXME/XXX marker."""
    items = _contract_invariant_items(text)
    assert items, "the Invariants section parsed to no items"
    numbers = [n for n, _ in items]
    assert numbers == list(
        range(1, len(numbers) + 1)
    ), f"the invariants are numbered {numbers}, not 1..{len(numbers)} in order"
    for number, body in items:
        words = _invariant_words(body)
        assert len(words) >= _MIN_BODY_WORDS and not (
            {w.strip(".,:;!?()[]").lower() for w in words} & _PLACEHOLDER_WORDS
        ), f"invariant {number} has no real text: {body!r}"
    assert len(items) == _INVARIANT_COUNT, (
        f"the contract states {len(items)} invariants and {_INVARIANT_COUNT} are committed: "
        "change `_INVARIANT_COUNT` in the same commit that adds or removes one"
    )
    return items


def test_contract_invariants_are_numbered_consecutively():
    """The contract's `## Invariants` list runs 1..N with no gap, no repeat, and no empty item.
    The former invariant 6 (a client never holds both review capabilities) was removed with the
    review tools and the list was renumbered only as far as the item after it, leaving 1-6 then 8;
    nothing noticed, so a reader could not tell a deleted rule from a missing one."""
    _checked_contract_invariants(_CONTRACT.read_text(encoding="utf-8"))


def test_a_deleted_trailing_invariant_and_a_vacuous_count_are_caught():
    """Deleting the last invariant leaves 1..N-1, which is consecutive, so only a count anchored
    outside the text can notice. The count used to be compared with the number of numbered-looking
    lines, which after the malformed check is the number of items: it could not differ. Cut the
    list back one invariant at a time, down to none, and each cut must fail."""
    text = _CONTRACT.read_text(encoding="utf-8")
    items = _checked_contract_invariants(text)
    heading_end = text.index("\n## Invariants\n") + len("\n## Invariants\n")
    for keep in range(len(items)):
        cut = text[:heading_end]
        if keep:
            cut = text[: text.index(f"\n{keep + 1}. ", heading_end)] + "\n"
        with pytest.raises(AssertionError):
            _checked_contract_invariants(cut)


def _invariants_doc(section: str) -> str:
    return f"# Contract\n\nintro\n\n## Invariants\n\n{section}\n## After\n\nprose\n"


_SEVEN = "".join(f"{n}. rule {n}\n   continued\n" for n in range(1, 8))


def test_contract_invariants_parse_handles_fences_and_numbering_spellings():
    """The parser is a block parse, not a line regex. Spellings of an eighth item that Markdown
    renders as part of item 7 are refused (each would otherwise fold in silently); text that is
    only shaped like a number, or sits in a code fence, is not mistaken for an item, and a fence
    holding a `## ` line does not cut the section short."""
    folded = [
        "8) x",
        "8 ) x",
        "(8) x",
        "**8.** x",
        "**8**. x",
        "__8.__ x",
        "> 8. x",
        "- 8. x",
        "   8. x",
        "8.x",
        "8. ",
        "8.",
        "9) skips a number",
        "(3) a column-0 cross-reference is a list item to Markdown",
    ]
    for spelling in folded:
        with pytest.raises(AssertionError, match="numbered-looking"):
            _contract_invariant_items(_invariants_doc(_SEVEN + spelling + "\n"))

    fence = "```\n## not a heading\n9. not an item\n```\n"
    tilde = "~~~~\n## not a heading\n~~~\n7. still inside\n~~~~\n"
    accepted = {
        "two spaces after the dot": (_SEVEN + "8.  text\n", 8),
        "a year inside a body": (_SEVEN + "   2026. A year.\n", 7),
        "a nested list": (_SEVEN + "   1. one\n   2. two\n   3. three\n", 7),
        "a nested list under item 1": (
            "1. rule\n   1. a\n   2. b\n" + "".join(f"{n}. r\n" for n in range(2, 8)),
            7,
        ),
        "a decimal": (_SEVEN + "   3.5 percent\n3.5 percent\n", 7),
        "numbered lines in a fence": (_SEVEN + fence, 7),
        "an invariant after a fence with a heading": (_SEVEN + fence + "8. after\n", 8),
        "a tilde fence holding a shorter tilde line": (_SEVEN + tilde + "8. after\n", 8),
    }
    for label, (section, count) in accepted.items():
        items = _contract_invariant_items(_invariants_doc(section))
        assert [n for n, _ in items] == list(range(1, count + 1)), label

    with pytest.raises(AssertionError, match="unclosed code fence"):
        _contract_invariant_items(_invariants_doc(_SEVEN + "```\n8. hidden\n"))
    with pytest.raises(AssertionError, match="more than one"):
        _contract_invariant_items(_invariants_doc(_SEVEN) + "\n## Invariants\n\n1. x\n")


@pytest.mark.parametrize(
    "mutate, expected",
    [
        (lambda t: t.rstrip("\n") + "\n8) An eighth invariant\n", "numbered-looking"),
        (lambda t: t.rstrip("\n") + "\n**8.** An eighth invariant\n", "numbered-looking"),
        (lambda t: t.rstrip("\n") + "\n   8. An eighth invariant\n", "numbered-looking"),
        (lambda t: t.rstrip("\n") + "\n8.An eighth invariant\n", "numbered-looking"),
        (lambda t: t.rstrip("\n") + "\n8. \n", "numbered-looking"),
        (lambda t: t.replace("\n## Invariants\n", "\n## Invariants (v2)\n"), "no `## Invariants`"),
        (lambda t: t.replace("\n## Invariants\n", "\n"), "no `## Invariants`"),
    ],
    ids=[
        "paren",
        "bold",
        "indented",
        "no-space",
        "empty-item",
        "heading-edited",
        "heading-missing",
    ],
)
def test_contract_invariants_reject_malformed_item_markers(mutate, expected):
    """The invariants guard must refuse a numbered-looking line it cannot count, and a missing
    heading, with a message; it used to fold `8) ...` into item 7 and raise a bare IndexError."""
    text = _CONTRACT.read_text(encoding="utf-8")
    assert (
        len(_checked_contract_invariants(text)) == _INVARIANT_COUNT
    )  # the unmutated contract passes
    with pytest.raises(AssertionError) as excinfo:
        _contract_invariant_items(mutate(text))
    assert expected in str(excinfo.value)


def _numbered(*numbers: int) -> str:
    return "".join(f"{n}. rule {n} text\n" for n in numbers)


def test_the_floor_tracks_the_server_and_a_commented_out_invariant_is_refused():
    """The count is pinned from both sides: the real contract states exactly `_INVARIANT_COUNT`, an
    eighth invariant fails until the pin is raised, and an invariant deleted by wrapping it in an
    HTML comment (the deletion a diff reader sees least) is not counted. (The server code names no
    numbered invariant, so there is nothing in it to derive the number from; the pin is the one
    committed copy.)"""
    text = _CONTRACT.read_text(encoding="utf-8")
    assert len(_checked_contract_invariants(text)) == _INVARIANT_COUNT

    with pytest.raises(AssertionError, match="committed"):
        _checked_contract_invariants(_invariants_doc(_numbered(*range(1, _INVARIANT_COUNT + 2))))

    sevens = _numbered(*range(1, _INVARIANT_COUNT + 1))
    last = _numbered(_INVARIANT_COUNT)
    head = _numbered(*range(1, _INVARIANT_COUNT))
    assert len(_checked_contract_invariants(_invariants_doc(sevens))) == _INVARIANT_COUNT
    for label, commented in {
        "one line": head + f"<!-- {last.strip()} -->\n",
        "a block": head + f"<!--\n{last}-->\n",
        "a block holding a heading": head + f"<!--\n## Hidden\n{last}-->\n",
        "the marker alone": head + "<!-- 7. -->\n",
    }.items():
        with pytest.raises(AssertionError):
            _checked_contract_invariants(_invariants_doc(commented))
        items = _contract_invariant_items(_invariants_doc(commented))
        assert [n for n, _ in items] == list(range(1, _INVARIANT_COUNT)), label

    # An invariant whose text is the comment is emptied, not kept; a commented-out eighth is not an
    # eighth; and a `## ` inside a comment does not cut the section short.
    with pytest.raises(AssertionError, match="numbered-looking"):
        _contract_invariant_items(_invariants_doc(head + "7. <!-- text -->\n"))
    assert len(_checked_contract_invariants(_invariants_doc(sevens + "<!-- 8. x -->\n"))) == 7
    cut = head + "<!--\n## Hidden\n-->\n" + last
    assert len(_checked_contract_invariants(_invariants_doc(cut))) == _INVARIANT_COUNT


def test_the_parser_surviving_mutants_are_killed_or_declared():
    """Every behaviour of the invariants parser that a mutant used to survive has a case here, or
    a decision stated in the parser's docstring (a bare `8.` with an indented body is refused)."""

    def count(section: str) -> int:
        return len(_contract_invariant_items(_invariants_doc(section)))

    def refused(section: str, message: str) -> None:
        with pytest.raises(AssertionError, match=message):
            _contract_invariant_items(_invariants_doc(section))

    # The numbers must run 1..N: a gap, a repeat and a swap each fail on that check alone.
    for label, run in {
        "gap": (1, 2, 3, 4, 5, 6, 8),
        "repeat": (1, 2, 3, 3, 5, 6, 7),
        "swap": (1, 2, 3, 5, 4, 6, 7),
    }.items():
        assert len(run) == _INVARIANT_COUNT, label
        with pytest.raises(AssertionError, match=f"numbered {re.escape(str(list(run)))}"):
            _checked_contract_invariants(_invariants_doc(_numbered(*run)))

    # A body is what a reader sees: invisible characters, a placeholder and a stub are empty.
    ok = _numbered(*range(1, 7))
    assert len(_checked_contract_invariants(_invariants_doc(ok + "7. rule seven text\n"))) == 7
    for body in ("TODO", "\u200b", "TBD to be filled", "a b", "- - -", "TODO write this later"):
        with pytest.raises(AssertionError, match="invariant 7 has no real text"):
            _checked_contract_invariants(_invariants_doc(ok + f"7. {body}\n"))

    # Fences: a fence is closed only by its own character, with no text after it, at least as long.
    hidden = "## Hidden\n"
    for label, fenced in {
        "a tilde line does not close a backtick fence": f"```\n~~~\n{hidden}```\n",
        "a backtick line does not close a tilde fence": f"~~~\n```\n{hidden}~~~\n",
        "a closer with text is not a closer": f"```\n``` info\n{hidden}```\n",
        "a longer closer closes": f"```\n{hidden}````\n",
        "a tilde fence may carry a backtick": f"~~~ a`b\n9. hidden\n{hidden}~~~\n",
        "a fence marker in a comment opens nothing": "<!--\n```\n-->\n",
        "a comment marker in a fence is text": "```\n<!--\n```\n",
    }.items():
        assert count(_SEVEN + fenced + "8. after\n") == 8, label
    assert count(_SEVEN + "```inline``` then text\n8. after\n") == 8, "an inline-code line"
    refused(_SEVEN + "<!-- never closed\n8. x\n", "unclosed HTML comment")

    # The section ends at the next level-1 or level-2 heading, ATX or setext, and not at a deeper
    # one; text under a `---` that is a thematic break, or a lazy continuation, ends nothing.
    ends = {
        "a level-2 heading": "## Other\n",
        "a level-1 heading": "# Other\n",
        "a heading with closing hashes": "## Other ##\n",
        "a heading indented one space": " ## Other\n",
        "an empty heading": "##\n",
        "a setext heading with ===": "Other\n=====\n",
        "a setext heading with ---": "Other\n-----\n",
        "a multi-line setext heading": "Other\nlines\n=====\n",
    }
    for label, heading in ends.items():
        assert count(_SEVEN + "\n" + heading + "\n8. not mine\n") == 7, label
    stays = {
        "a level-3 heading": "### Sub\n\n",
        "a tab after the hashes": "###\tSub\n\n",
        "a thematic break": "---\n",
        "a thematic break after a blank line": "\n---\n",
        "a break after a paragraph and a blank": "\nPlain paragraph\n\n---\n",
        "two thematic breaks": "\n---\n---\n",
        "a thematic break after a fence": "```\ncode\n```\n---\n",
        "a level-3 heading over a break": "\n### Sub\n---\n",
        "a lazy continuation": "lazy line\n===\n",
        "an indented paragraph": "\n   Indented text\n===\n",
        "a list item": "\n- bullet\n---\n",
        "a quote": "\n> quote\n===\n",
        "a hash without a space": "#tag\n",
        "a heading in a comment": "<!--\n## Other\n-->\n",
        "a setext heading in a comment": "<!--\nOther\n===\n-->\n",
    }
    for label, text in stays.items():
        assert count(_SEVEN + text + "8. mine\n") == 8, label

    # Heading spellings Markdown renders as `## Invariants`, and ones it does not.
    for label, heading in {
        "closing hashes": "## Invariants ##",
        "closing hashes and trailing spaces": "## Invariants ##  ",
        "indented one space": " ## Invariants",
        "indented three spaces": "   ## Invariants",
        "trailing spaces": "## Invariants   ",
        "a tab": "##\tInvariants",
        "a trailing comment": "## Invariants <!-- list -->",
    }.items():
        doc = f"# Contract\n\n{heading}\n\n{_SEVEN}\n## After\n\nprose\n"
        assert len(_contract_invariant_items(doc)) == 7, label
    for label, heading in {
        "four spaces is code": "    ## Invariants",
        "level 1": "# Invariants",
        "level 3": "### Invariants",
        "another word": "## Invariants and more",
        "no space": "##Invariants",
    }.items():
        doc = f"# Contract\n\n{heading}\n\n{_SEVEN}\n## After\n\nprose\n"
        with pytest.raises(AssertionError, match="no `## Invariants`"):
            _contract_invariant_items(doc)
    doc = f"# Contract\n\n<!--\n## Invariants\n-->\n\n{_SEVEN}\n## After\n"
    with pytest.raises(AssertionError, match="no `## Invariants`"):
        _contract_invariant_items(doc)

    # Digits: only ASCII digits make an item; a fullwidth or Arabic-Indic number is body text.
    for digit in ("\uff18", "\u0668"):
        assert count(_SEVEN + f"{digit}. text\n") == 7, digit
        assert count(_SEVEN + f"{digit}.text\n") == 7, digit
        assert count(_SEVEN + f"({digit}) text\n") == 7, digit
    # A tab after the dot is a list marker to Markdown; a bare marker with its body below is refused.
    assert count(_SEVEN + "8.\ttext\n") == 8
    refused(_SEVEN + "8.\n   body on the next line\n", "numbered-looking")


# ── HTTP transport ───────────────────────────────────────────────────────────


@pytest.fixture
def client(mcp_home):
    from fastapi.testclient import TestClient

    app = build_app(dream_studio_home=mcp_home)
    return TestClient(app), mcp_home


def test_health_endpoint_needs_no_auth(client):
    mcp_client, _home = client
    resp = mcp_client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "healthy"


def test_mcp_endpoint_refuses_missing_auth(client):
    mcp_client, _home = client
    resp = mcp_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert resp.status_code == 401


def test_mcp_endpoint_refuses_wrong_token(client):
    mcp_client, home = client
    auth.ensure_token(dream_studio_home=home)
    resp = mcp_client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        headers={"Authorization": "Bearer wrong"},
    )
    assert resp.status_code == 401


def test_mcp_endpoint_serves_a_tool_call_with_the_right_token(client):
    mcp_client, home = client
    token, _ = auth.ensure_token(dream_studio_home=home)
    resp = mcp_client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ds_doctor", "arguments": {}},
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    assert resp.json()["result"]["isError"] is False


def test_mcp_endpoint_returns_202_for_a_notification(client):
    mcp_client, home = client
    token, _ = auth.ensure_token(dream_studio_home=home)
    resp = mcp_client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 202


def test_mcp_endpoint_rejects_malformed_json_body(client):
    mcp_client, home = client
    token, _ = auth.ensure_token(dream_studio_home=home)
    resp = mcp_client.post(
        "/mcp",
        content=b"not json",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    assert resp.status_code == 400


# ── no destructive tool sneaks into the curated set ─────────────────────────


def test_no_read_only_tool_name_suggests_a_write_or_destructive_action():
    """A cheap standing guard, not a substitute for reading tools.py: a tool that
    claims to be read-only (required_capability=None) but is named like a mutation is
    exactly the kind of thing this registry is scoped to exclude. A tool that DOES
    declare a capability is deliberately a mutation -- reviewed via that declaration,
    not by this substring check (see test_every_declared_capability_is_a_known_one)."""
    forbidden_substrings = (
        "delete",
        "purge",
        "uninstall",
        "record",
        "execute",
        "write",
        "create",
        "close",
        "start",
        "block",
        "unblock",
        "rotate",
    )
    for tool in TOOLS:
        if tool.required_capability is not None:
            continue
        lowered = tool.name.lower()
        hits = [w for w in forbidden_substrings if w in lowered]
        assert not hits, f"{tool.name} looks like a write/destructive tool: {hits}"


def test_every_capability_gated_tool_name_is_forthright_about_it():
    """The flip side of the guard above: a tool that DOES mutate state must not be
    named to look read-only -- required_capability is the enforcement mechanism, but
    the name is what a human skimming tools/list sees first."""
    mutation_hints = (
        "start",
        "done",
        "close",
        "dispatch",
        "run",
        "record",
        "mutate",
        "create",
        "advance",
        "add",
    )
    for tool in TOOLS:
        if tool.required_capability is None:
            continue
        lowered = tool.name.lower()
        assert any(
            hint in lowered for hint in mutation_hints
        ), f"{tool.name} is capability-gated but its name gives no hint it mutates state"


# ── the token is never disclosed by `ds mcp serve` ──────────────────────────


def _serve_stderr(mcp_home, monkeypatch, capsys, *, host="127.0.0.1"):
    """Run the `serve` dispatch path with uvicorn.run stubbed out, and return stderr."""
    import argparse

    import uvicorn

    from interfaces.cli.commands import mcp as mcp_cmd

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    args = argparse.Namespace(mcp_command="serve", host=host, port=8765)
    mcp_cmd.dispatch(args, source_root=mcp_home, dream_studio_home=mcp_home)
    return capsys.readouterr().err


def test_serve_never_prints_the_token_on_first_run(mcp_home, monkeypatch, capsys):
    """Round 1 finding: `serve` used to print the freshly-generated token to stderr,
    while the docs and auth.py's own docstring claimed it never does -- a real
    disclosure path, since a long-running server's stderr commonly ends up captured
    in a log (systemd, docker logs, CI)."""
    err = _serve_stderr(mcp_home, monkeypatch, capsys)
    token = auth.read_token(dream_studio_home=mcp_home)
    assert token is not None, "serve should have generated a token"
    assert token not in err
    assert "ds mcp token" in err


def test_serve_never_prints_the_token_on_a_later_run(mcp_home, monkeypatch, capsys):
    """Same property on a run where the token already existed (the common case)."""
    token, _ = auth.ensure_token(dream_studio_home=mcp_home)
    err = _serve_stderr(mcp_home, monkeypatch, capsys)
    assert token not in err
    assert "ds mcp token" in err


def test_serve_still_warns_on_non_localhost_bind(mcp_home, monkeypatch, capsys):
    err = _serve_stderr(mcp_home, monkeypatch, capsys, host="0.0.0.0")
    assert "0.0.0.0" in err
    assert "WARNING" in err


# ── `ds mcp client` CLI, end to end ─────────────────────────────────────────


def _client_dispatch(mcp_home, subcommand, **kwargs):
    import argparse

    from interfaces.cli.commands import mcp as mcp_cmd

    args = argparse.Namespace(mcp_command="client", mcp_client_command=subcommand, **kwargs)
    mcp_cmd.dispatch(args, source_root=mcp_home, dream_studio_home=mcp_home)


def test_cli_client_add_issues_a_token_that_authenticates(mcp_home, capsys):
    _client_dispatch(mcp_home, "add", name="fulcrum", capabilities="verified_run:read")
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    identity = auth.authenticate(f"Bearer {payload['token']}", dream_studio_home=mcp_home)
    assert identity == auth.Identity(name="fulcrum", capabilities=frozenset({"verified_run:read"}))


def test_cli_client_add_reports_a_validation_error_without_raising(mcp_home, capsys):
    _client_dispatch(mcp_home, "add", name="x", capabilities="not:real")
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "unknown capability" in payload["error"]


def test_cli_client_list_reports_every_client(mcp_home, capsys):
    _client_dispatch(mcp_home, "add", name="a", capabilities="verified_run:read")
    capsys.readouterr()
    _client_dispatch(mcp_home, "list")
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["clients"]["a"]["capabilities"] == ["verified_run:read"]


def test_cli_client_revoke_removes_access(mcp_home, capsys):
    _client_dispatch(mcp_home, "add", name="a", capabilities="verified_run:read")
    token = json.loads(capsys.readouterr().out)["token"]
    _client_dispatch(mcp_home, "revoke", name="a")
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert auth.authenticate(f"Bearer {token}", dream_studio_home=mcp_home) is None


def test_cli_client_rotate_replaces_the_token(mcp_home, capsys):
    _client_dispatch(mcp_home, "add", name="a", capabilities="verified_run:read")
    old_token = json.loads(capsys.readouterr().out)["token"]
    _client_dispatch(mcp_home, "rotate", name="a")
    new_token = json.loads(capsys.readouterr().out)["token"]
    assert new_token != old_token
    assert auth.authenticate(f"Bearer {old_token}", dream_studio_home=mcp_home) is None
    assert auth.authenticate(f"Bearer {new_token}", dream_studio_home=mcp_home) is not None
