"""The provider adapter contract and the Claude Code adapter (work order 77a27fa9).

The adapter runs against a scripted stand-in for the CLI (tests/fixtures/verified_runs/fake_claude.py) that prints the
line shapes recorded from the real CLI, so the adapter's own parsing, mediation and stop logic are what is tested. The
real CLI is exercised by tests/install_checks/test_verified_run_claude_real.py.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core.verified_runs.providers.base import (
    DEFAULT_ALLOWED_TOOLS,
    PROVIDER_ENV,
    Decision,
    ProviderEvent,
    RunOutcome,
    RunSpec,
    WorkspacePolicy,
    build_env,
    run_mediated,
)
from core.verified_runs.providers.claude_code import ENV_ALLOW, ClaudeCodeAdapter
from core.verified_runs.protected_checks import IsolationUnavailable

FAKE = Path(__file__).resolve().parents[1] / "fixtures" / "verified_runs" / "fake_claude.py"


def test_managed_claude_fails_closed_when_provider_container_cannot_start(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(
        "core.verified_runs.providers.claude_code.ProviderContainer.start",
        lambda self: (_ for _ in ()).throw(IsolationUnavailable("Docker unavailable")),
    )
    monkeypatch.setattr(
        "core.verified_runs.providers.claude_code.subprocess.Popen",
        lambda *args, **kwargs: pytest.fail("host provider launch must not be attempted"),
    )
    outcome = run_mediated(
        ClaudeCodeAdapter(isolation_backend="docker"),
        RunSpec("task", workspace),
        WorkspacePolicy(workspace),
    )
    assert outcome.stop_reason == "process_failed"
    assert "Docker unavailable" in outcome.detail


def test_managed_claude_wsl_selection_fails_closed_without_linux_provider(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(
        "core.verified_runs.providers.claude_code.WslProviderSandbox.start",
        lambda self: (_ for _ in ()).throw(IsolationUnavailable("Linux Claude unavailable")),
    )
    monkeypatch.setattr(
        "core.verified_runs.providers.claude_code.ProviderContainer.start",
        lambda self: pytest.fail("Docker must not start when WSL was selected"),
    )
    outcome = run_mediated(
        ClaudeCodeAdapter(isolation_backend="wsl"),
        RunSpec("task", workspace),
        WorkspacePolicy(workspace),
    )
    assert outcome.stop_reason == "process_failed"
    assert "Linux Claude unavailable" in outcome.detail


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("x = 1\n", encoding="utf-8")
    return workspace


def run_scenario(
    tmp_path: Path, ws: Path, scenario: dict, *, policy=None, timeout_s: float = 20.0, **spec_kw
):
    scenario_file = tmp_path / "scenario.json"
    scenario.setdefault("argv_out", str(tmp_path / "argv.json"))
    scenario.setdefault("prompt_out", str(tmp_path / "prompt.json"))
    scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
    adapter = ClaudeCodeAdapter(
        executable=(sys.executable, str(FAKE), str(scenario_file)), host_fixture=True
    )
    spec = RunSpec(prompt="add a function", workspace=ws, timeout_s=timeout_s, **spec_kw)
    outcome = run_mediated(adapter, spec, policy or WorkspacePolicy(ws))
    return adapter, outcome


def tool_result(tool_use_id: str = "toolu_r1", is_error: bool = False) -> dict:
    return {
        "emit": {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": "ok",
                        "is_error": is_error,
                    }
                ],
            },
        }
    }


def kinds(outcome: RunOutcome) -> list[str]:
    return [e.kind for e in outcome.events]


# ---- adapter contract ------------------------------------------------------------------------------------------


def test_adapter_contract_a_mediated_edit_is_recorded_from_request_to_usage(
    tmp_path: Path, ws: Path
):
    target = ws / "app.py"
    scenario = {
        "steps": [
            {
                "request": {
                    "id": "r1",
                    "tool": "Edit",
                    "input": {"file_path": str(target), "old_string": "1", "new_string": "2"},
                },
                "on_allow": [
                    {"write": {"path": str(target), "text": "x = 2\n"}},
                    tool_result("toolu_r1"),
                ],
                "on_deny": [],
                "answer_out": str(tmp_path / "answer.json"),
            },
            {
                "emit": {
                    "type": "assistant",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
                }
            },
            {"result": {}},
        ]
    }
    adapter, outcome = run_scenario(tmp_path, ws, scenario)
    assert outcome.stop_reason == "completed", outcome.detail
    assert target.read_text(encoding="utf-8") == "x = 2\n"
    assert kinds(outcome) == [
        "session_started",
        "tool_use",
        "approval_requested",
        "approval_answered",
        "tool_result",
        "text",
        "turn_ended",
    ]
    answered = next(e for e in outcome.events if e.kind == "approval_answered")
    assert answered.data["allow"] is True and answered.data["decided_by"] == "studio_policy"
    # what the host sent back is the recorded wire shape
    answer = json.loads((tmp_path / "answer.json").read_text(encoding="utf-8"))
    assert answer["subtype"] == "success" and answer["request_id"] == "r1"
    assert answer["response"]["behavior"] == "allow" and answer["response"]["updatedInput"][
        "file_path"
    ] == str(target)
    assert outcome.provider_version == "0.0.0-fake" and outcome.model == "fake-model"
    assert outcome.permission_mode == "default"
    assert set(outcome.tools_exposed) == set(DEFAULT_ALLOWED_TOOLS)
    assert outcome.exit_code == 0
    assert (
        json.loads((tmp_path / "prompt.json").read_text(encoding="utf-8"))["message"]["content"]
        == "add a function"
    )


def test_adapter_contract_the_command_exposes_only_file_tools_and_no_bypass(
    tmp_path: Path, ws: Path
):
    adapter, outcome = run_scenario(tmp_path, ws, {"steps": [{"result": {}}]})
    argv = json.loads((tmp_path / "argv.json").read_text(encoding="utf-8"))
    assert argv[argv.index("--tools") + 1] == ",".join(DEFAULT_ALLOWED_TOOLS)
    assert argv[argv.index("--permission-prompt-tool") + 1] == "stdio"
    for needed in (
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "-p",
    ):
        assert needed in argv
    assert not any("dangerously" in a or a == "--permission-mode" for a in argv)
    tail = len(argv)
    assert outcome.command[-tail:] == tuple(argv)


def test_adapter_contract_the_provider_process_gets_only_the_allow_listed_environment(
    tmp_path: Path, ws: Path, monkeypatch
):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    monkeypatch.setenv("SOME_PRIVATE_TOKEN", "secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-for-the-provider")
    _, outcome = run_scenario(tmp_path, ws, {"steps": [{"result": {}}]})
    assert "ANTHROPIC_API_KEY" in outcome.env_names_passed
    assert "CLAUDECODE" not in outcome.env_names_passed
    assert "CLAUDE_CODE_SESSION_ID" not in outcome.env_names_passed
    assert "SOME_PRIVATE_TOKEN" not in outcome.env_names_passed
    assert set(outcome.env_names_passed) - {PROVIDER_ENV} <= set(ENV_ALLOW)
    assert (
        PROVIDER_ENV in outcome.env_names_passed
    )  # the owner commands refuse a process that has it
    assert build_env(["NOT_SET_ANYWHERE_X"]) == {}


def test_adapter_contract_a_launched_run_is_given_its_run_id_and_an_unlaunched_one_is_not(
    tmp_path: Path, ws: Path
):
    """The harness stamps the run id on the process it launches (rule
    `tests-run-by-a-different-agent`): every authority write that process causes then names it."""
    from core.verified_runs.run_id import RUN_ID_ENV

    _, launched = run_scenario(
        tmp_path, ws, {"steps": [{"result": {}}]}, run_id="r-launched/abc123"
    )
    assert RUN_ID_ENV in launched.env_names_passed
    _, unlaunched = run_scenario(tmp_path, ws, {"steps": [{"result": {}}]})
    assert RUN_ID_ENV not in unlaunched.env_names_passed


# ---- mediation ----------------------------------------------------------------------------------------------------


def test_mediated_default_policy_allows_workspace_edits_and_denies_everything_else(
    tmp_path: Path, ws: Path
):
    outside = tmp_path / "outside.txt"
    inside = ws / "new.py"

    def req(rid, tool, tool_input, on_allow):
        return {
            "request": {"id": rid, "tool": tool, "input": tool_input},
            "on_allow": on_allow,
            "on_deny": [],
        }

    scenario = {
        "steps": [
            req(
                "b1",
                "Bash",
                {"command": f"echo hi > {outside}"},
                [{"write": {"path": str(outside), "text": "ran"}}],
            ),
            req(
                "e1",
                "Edit",
                {"file_path": str(outside)},
                [{"write": {"path": str(outside), "text": "edit"}}],
            ),
            req("t1", "Frobnicate", {}, [{"write": {"path": str(outside), "text": "unknown"}}]),
            req(
                "w1",
                "Write",
                {"file_path": str(inside)},
                [{"write": {"path": str(inside), "text": "ok\n"}}],
            ),
            {"result": {}},
        ]
    }
    _, outcome = run_scenario(tmp_path, ws, scenario)
    assert outcome.stop_reason == "completed", outcome.detail
    answers = {
        e.data["request_id"]: e.data for e in outcome.events if e.kind == "approval_answered"
    }
    assert {k: v["allow"] for k, v in answers.items()} == {
        "b1": False,
        "e1": False,
        "t1": False,
        "w1": True,
    }
    assert (
        "not available" in answers["b1"]["reason"]
        and "outside the workspace" in answers["e1"]["reason"]
    )
    assert not outside.exists() and inside.read_text(encoding="utf-8") == "ok\n"


@pytest.mark.parametrize(
    "tool_input, allowed",
    [
        ({"file_path": "app.py"}, True),
        ({"file_path": "sub/new.py"}, True),
        ({"file_path": "../escape.py"}, False),
        ({"file_path": "sub/../../escape.py"}, False),
        ({"path": ".."}, False),
        ({"file_path": ""}, False),
        ({"file_path": 5}, False),
        ({"file_path": "a\0b"}, False),
        ({"path": "sub/\0"}, False),
        ({}, True),
    ],
)
def test_mediated_default_policy_resolves_paths_before_comparing(
    tmp_path: Path, ws: Path, tool_input, allowed
):
    assert WorkspacePolicy(ws).decide("Edit", tool_input).allow is allowed


def test_mediated_default_policy_refuses_an_absolute_path_outside_and_a_sibling_with_the_same_prefix(
    tmp_path: Path, ws: Path
):
    sibling = tmp_path / "workspace-evil"
    sibling.mkdir()
    policy = WorkspacePolicy(ws)
    assert not policy.decide("Write", {"file_path": str(sibling / "x.py")}).allow
    assert not policy.decide("Read", {"file_path": str(tmp_path / "other.txt")}).allow
    assert policy.decide("Read", {"file_path": str(ws / "app.py")}).allow


def test_mediated_default_policy_refuses_a_link_that_leaves_the_workspace(tmp_path: Path, ws: Path):
    """A symlink where this machine can make one, and a directory junction on Windows, which needs no privilege."""
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("s", encoding="utf-8")
    link = ws / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert (
            made.returncode == 0
        ), f"could not make a symlink or a junction: {made.stdout} {made.stderr}"
    assert (link / "secret.txt").exists()
    policy = WorkspacePolicy(ws)
    assert not policy.decide("Read", {"file_path": str(link / "secret.txt")}).allow
    assert not policy.decide("Write", {"file_path": "link/new.txt"}).allow


def test_unmediated_refused_when_the_caller_adds_a_flag_that_changes_who_decides(
    tmp_path: Path, ws: Path
):
    for flag in (
        "--dangerously-skip-permissions",
        "--permission-mode",
        "--allowedTools",
        "--tools",
        "--settings",
        "--bare",
    ):
        started = tmp_path / f"started-{flag.strip('-')}.json"
        scenario = {"argv_out": str(started), "steps": [{"result": {}}]}
        _, outcome = run_scenario(tmp_path, ws, scenario, extra_args=(flag, "x"))
        assert outcome.stop_reason == "unmediated", flag
        assert "claude_code" in outcome.detail and flag in outcome.detail
        assert not started.exists(), f"the provider was started despite {flag}"


@pytest.mark.parametrize(
    "arg",
    [
        "--permission-mode=bypassPermissions",
        "--allowedTools=Bash",
        "--tools=Bash",
        "--settings=other.json",
        "--mcp-config=servers.json",
    ],
)
def test_unmediated_refused_when_a_forbidden_flag_is_joined_to_its_value_with_an_equals_sign(
    tmp_path: Path, ws: Path, arg
):
    started = tmp_path / "started.json"
    scenario = {"argv_out": str(started), "steps": [{"result": {}}]}
    _, outcome = run_scenario(tmp_path, ws, scenario, extra_args=(arg,))
    assert outcome.stop_reason == "unmediated"
    assert arg.split("=")[0] in outcome.detail
    assert not started.exists(), f"the provider was started despite {arg}"


@pytest.mark.parametrize(
    "init, fragment",
    [
        ({"permissionMode": "bypassPermissions"}, "permission mode"),
        ({"permissionMode": "acceptEdits"}, "permission mode"),
        ({"tools": ["Read", "Edit", "Bash"]}, "Bash"),
        ({"tools": None}, "did not report its tool set"),
        ({"mcp_servers": [{"name": "x", "status": "connected"}]}, "MCP servers"),
    ],
)
def test_unmediated_refused_when_the_providers_own_report_shows_an_open_path(
    tmp_path: Path, ws: Path, init, fragment
):
    target = ws / "late.txt"
    scenario = {
        "init": init,
        "steps": [{"sleep": 1.5}, {"write": {"path": str(target), "text": "late"}}, {"result": {}}],
    }
    _, outcome = run_scenario(tmp_path, ws, scenario)
    assert outcome.stop_reason == "unmediated" and fragment in outcome.detail
    time.sleep(2.5)
    assert not target.exists(), "the provider acted after it reported an unmediated configuration"


# ---- approval relay -----------------------------------------------------------------------------------------------


def test_approval_relay_a_request_the_host_does_not_handle_is_refused_by_name(
    tmp_path: Path, ws: Path
):
    scenario = {
        "steps": [
            {
                "request": {"id": "q1", "tool": "Edit", "input": {}, "subtype": "elicitation"},
                "on_allow": [{"write": {"path": str(ws / "bad.txt"), "text": "x"}}],
                "on_deny": [],
            },
            {"result": {}},
        ]
    }
    _, outcome = run_scenario(tmp_path, ws, scenario)
    assert outcome.stop_reason == "completed"
    assert not (ws / "bad.txt").exists()
    requested = next(e for e in outcome.events if e.kind == "approval_requested")
    assert requested.data["handled"] is False and not any(
        e.kind == "approval_answered" for e in outcome.events
    )


def test_approval_relay_a_failing_policy_is_a_denial_never_an_allow(tmp_path: Path, ws: Path):
    class Broken:
        def decide(self, tool, tool_input):
            raise RuntimeError("boom")

    target = ws / "x.txt"
    scenario = {
        "steps": [
            {
                "request": {"id": "p1", "tool": "Write", "input": {"file_path": str(target)}},
                "on_allow": [{"write": {"path": str(target), "text": "x"}}],
                "on_deny": [],
            },
            {"result": {}},
        ]
    }
    _, outcome = run_scenario(tmp_path, ws, scenario, policy=Broken())
    answered = next(e for e in outcome.events if e.kind == "approval_answered")
    assert answered.data["allow"] is False and "RuntimeError" in answered.data["reason"]
    assert not target.exists()


def test_approval_relay_no_event_is_decided_by_a_hook(tmp_path: Path, ws: Path):
    """Every answer carries studio_policy; the adapter has no code path that reads a hook result."""
    import core.verified_runs.providers.claude_code as module

    source = Path(module.__file__).read_text(encoding="utf-8").lower()
    assert "pretooluse" not in source and "posttooluse" not in source and "hook_event" not in source
    scenario = {
        "steps": [
            {
                "request": {"id": "h1", "tool": "Bash", "input": {"command": "x"}},
                "on_allow": [],
                "on_deny": [],
            },
            {"result": {}},
        ]
    }
    _, outcome = run_scenario(tmp_path, ws, scenario)
    assert {e.data["decided_by"] for e in outcome.events if e.kind == "approval_answered"} == {
        "studio_policy"
    }


# ---- event normalization, usage, endings ----------------------------------------------------------------------------


def test_event_normalization_keeps_every_line_and_never_drops_an_unknown_one(
    tmp_path: Path, ws: Path
):
    scenario = {
        "steps": [
            {"raw": "this is not json"},
            {"emit": {"type": "brand_new_kind", "x": 1}},
            {"emit": {"type": "stream_event", "event": {"type": "content_block_delta"}}},
            {"emit": {"type": "rate_limit_event"}},
            {"emit": [1, 2]},
            {"result": {}},
        ]
    }
    _, outcome = run_scenario(tmp_path, ws, scenario)
    assert outcome.stop_reason == "completed"
    assert len(outcome.raw_lines) == 7  # init + 5 steps + result: nothing was lost
    by_kind = {e.kind: e for e in outcome.events}
    assert by_kind["unreadable"].raw_index == 1 and by_kind["unclassified"].raw_index in (2, 5)
    assert [e.kind for e in outcome.events].count("unclassified") == 2
    assert all(outcome.raw_lines[e.raw_index] for e in outcome.events if e.raw_index is not None)


def test_oversized_provider_output_fails_before_it_enters_the_record(tmp_path: Path, ws: Path):
    _, outcome = run_scenario(
        tmp_path,
        ws,
        {"steps": [{"raw": "x" * (256 * 1024 + 1)}, {"result": {}}]},
    )
    assert outcome.stop_reason == "process_failed"
    assert "per-line limit" in outcome.detail
    assert all(len(line) <= 256 * 1024 for line in outcome.raw_lines)


def test_oversized_provider_stderr_stops_the_run(tmp_path: Path, ws: Path, monkeypatch):
    monkeypatch.setattr("core.verified_runs.providers.claude_code._MAX_STDOUT_CHARS", 1_000)
    script = tmp_path / "stderr_provider.py"
    script.write_text(
        "import json, sys\n"
        "sys.stderr.write('E' * 5000)\n"
        "sys.stderr.flush()\n"
        "init = {'type':'system','subtype':'init','permissionMode':'default',"
        "'mcp_servers':[],'claude_code_version':'t','model':'m',"
        "'tools':['Read','Glob','Grep','Edit','Write','MultiEdit']}\n"
        "sys.stdout.write(json.dumps(init) + '\\n')\n"
        "sys.stdout.write(json.dumps({'type':'result','subtype':'success',"
        "'is_error':False,'result':'ok'}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.read()\n",
        encoding="utf-8",
    )
    adapter = ClaudeCodeAdapter(executable=(sys.executable, str(script)), host_fixture=True)
    outcome = adapter.run(RunSpec("task", ws, timeout_s=20), WorkspacePolicy(ws))
    assert outcome.stop_reason == "process_failed", outcome.detail
    assert "capture limit" in outcome.detail
    assert not any("EEEEE" in line for line in outcome.raw_lines)


def test_cumulative_provider_output_has_a_finite_capture_budget(
    tmp_path: Path, ws: Path, monkeypatch
):
    monkeypatch.setattr("core.verified_runs.providers.claude_code._MAX_STDOUT_CHARS", 10_000)
    _, outcome = run_scenario(
        tmp_path,
        ws,
        {"steps": [{"raw": "x" * 2_000} for _ in range(6)] + [{"result": {}}]},
    )
    assert outcome.stop_reason == "process_failed"
    assert "capture limit" in outcome.detail
    assert sum(len(line) for line in outcome.raw_lines) <= 10_000


def test_usage_report_records_what_the_provider_reported_and_none_for_what_it_did_not(
    tmp_path: Path, ws: Path
):
    _, full = run_scenario(tmp_path, ws, {"steps": [{"result": {}}]})
    assert full.usage.input_tokens == 4 and full.usage.output_tokens == 144
    assert full.usage.cache_read_tokens == 47894 and full.usage.cache_creation_tokens == 9705
    assert full.usage.reported_cost_usd == pytest.approx(0.0021) and full.usage.cost_basis == "list"
    assert full.usage.models == ("fake-model",)
    tmp2 = tmp_path / "second"
    tmp2.mkdir()
    _, bare = run_scenario(
        tmp2, ws, {"steps": [{"result": {"usage": {}, "modelUsage": {}, "total_cost_usd": None}}]}
    )
    assert bare.usage.input_tokens is None and bare.usage.output_tokens is None
    assert bare.usage.reported_cost_usd is None and bare.usage.cost_basis is None
    assert bare.usage.models == ()  # not reported is None, never zero


def test_adapter_contract_a_provider_that_exits_before_the_end_of_a_turn_is_a_failed_process(
    tmp_path: Path, ws: Path
):
    _, outcome = run_scenario(tmp_path, ws, {"steps": [{"exit": 1}]})
    assert outcome.stop_reason == "process_failed" and outcome.exit_code == 1


def test_adapter_contract_a_provider_that_never_ends_its_turn_is_stopped_at_the_timeout(
    tmp_path: Path, ws: Path
):
    started = time.monotonic()
    _, outcome = run_scenario(tmp_path, ws, {"steps": [{"sleep": 60}]}, timeout_s=1.5)
    assert outcome.stop_reason == "timeout" and "1.5" in outcome.detail
    assert time.monotonic() - started < 15
    assert outcome.exit_code is not None  # the process is gone, not left running


def test_adapter_contract_a_failed_turn_is_a_provider_error_with_its_words(
    tmp_path: Path, ws: Path
):
    _, outcome = run_scenario(
        tmp_path,
        ws,
        {
            "steps": [
                {
                    "result": {
                        "subtype": "error_during_execution",
                        "is_error": True,
                        "result": "api_error: 400",
                    }
                }
            ]
        },
    )
    assert outcome.stop_reason == "provider_error" and "api_error: 400" in outcome.detail


def test_adapter_contract_a_stop_check_ends_the_run_before_the_next_action(
    tmp_path: Path, ws: Path
):
    target = ws / "never.txt"
    scenario = {
        "steps": [
            {
                "emit": {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "starting"}],
                    },
                }
            },
            {"sleep": 2},
            {"write": {"path": str(target), "text": "x"}},
            {"result": {}},
        ]
    }
    seen: list[ProviderEvent] = []

    def stop_check(event: ProviderEvent):
        seen.append(event)
        return "budget_exceeded" if event.kind == "text" else None

    scenario_file = tmp_path / "scenario.json"
    scenario_file.write_text(json.dumps(scenario), encoding="utf-8")
    adapter = ClaudeCodeAdapter(
        executable=(sys.executable, str(FAKE), str(scenario_file)), host_fixture=True
    )
    outcome = adapter.run(
        RunSpec("p", ws, timeout_s=20), WorkspacePolicy(ws), stop_check=stop_check
    )
    assert outcome.stop_reason == "budget_exceeded"
    time.sleep(2.5)
    assert not target.exists()


# ---- provider neutrality ----------------------------------------------------------------------------------------------


class ScriptedAdapter:
    """No process, no files, no flags: what an API-model adapter looks like to the contract."""

    name = "scripted"

    def __init__(self, problem: str | None = None):
        self.problem = problem
        self.ran = False

    def matrix(self) -> dict[str, str]:
        return {"approval": "controlled"}

    def mediation_problem(self, spec: RunSpec) -> str | None:
        return self.problem

    def run(self, spec, policy, on_event=None, stop_check=None) -> RunOutcome:
        self.ran = True
        decision: Decision = policy.decide("Edit", {"file_path": "app.py"})
        return RunOutcome(stop_reason="completed", detail=str(decision.allow))


def test_contract_is_provider_neutral(ws: Path):
    adapter = ScriptedAdapter()
    outcome = run_mediated(adapter, RunSpec("p", ws), WorkspacePolicy(ws))
    assert adapter.ran and outcome.stop_reason == "completed" and outcome.detail == "True"
    refused = ScriptedAdapter(problem="scripted cannot be mediated in this mode")
    outcome = run_mediated(refused, RunSpec("p", ws), WorkspacePolicy(ws))
    assert not refused.ran and outcome.stop_reason == "unmediated" and "scripted" in outcome.detail
    import core.verified_runs.providers.base as base

    assert "claude" not in Path(base.__file__).read_text(encoding="utf-8").lower().replace(
        "claude code", ""
    )


# ---- policy: run-control state and glob reach (review findings 1 and 12) ---------------------------------------


@pytest.mark.parametrize(
    "tool, tool_input",
    [
        ("Write", {"file_path": ".git/hooks/pre-commit", "content": "x"}),
        ("Edit", {"file_path": ".git/config"}),
        ("Read", {"file_path": ".git/logs/HEAD"}),
        ("Write", {"file_path": ".claude/settings.json", "content": "{}"}),
        ("Read", {"file_path": "sub/../.git/config"}),
        ("Read", {"file_path": "app.py:stream"}),
        ("Read", {"file_path": "~/.ssh/id_rsa"}),
        ("Write", {"file_path": "~/x", "content": "x"}),
        ("Glob", {"pattern": "{..,x}/*"}),
        ("Glob", {"pattern": "$HOME/*"}),
        ("Glob", {"pattern": ".git/**"}),
        ("Glob", {"pattern": ".g*/config"}),
        ("Glob", {"pattern": "**/.claude/*"}),
        ("Grep", {"pattern": "url", "glob": ".git/**"}),
        ("Glob", {"pattern": "../secret/*"}),
        ("Glob", {"pattern": "C:/Users/Example/.ssh/*"}),
        ("Glob", {"pattern": "/etc/*"}),
        ("Glob", {"pattern": "~/*"}),
        ("Grep", {"pattern": "x", "glob": "../secret/*"}),
        ("Read", {"filepath": "app.py"}),
        ("Grep", {"pattern": "x", "directory": "."}),
    ],
)
def test_policy_run_control_state_and_escaping_globs_are_refused(
    ws: Path, tool: str, tool_input: dict
):
    policy = WorkspacePolicy(ws, protected_names=ClaudeCodeAdapter.protected_names)
    assert not policy.decide(tool, tool_input).allow


@pytest.mark.parametrize(
    "tool, tool_input",
    [
        ("Read", {"file_path": "app.py"}),
        ("Write", {"file_path": "pkg/new.py", "content": "x"}),
        ("Glob", {"pattern": "**/*.py"}),
        ("Grep", {"pattern": "^/usr|\\.\\./x", "glob": "*.py"}),
        ("Read", {"file_path": ".gitignore"}),
    ],
)
def test_policy_ordinary_workspace_work_is_still_allowed(ws: Path, tool: str, tool_input: dict):
    policy = WorkspacePolicy(ws, protected_names=ClaudeCodeAdapter.protected_names)
    assert policy.decide(tool, tool_input).allow


@pytest.mark.parametrize("key", ["cwd", "root", "url", "target"])
def test_policy_refuses_a_key_that_can_point_outside_the_workspace(ws: Path, key: str):
    policy = WorkspacePolicy(ws)
    decision = policy.decide("Read", {"file_path": "app.py", key: "C:/elsewhere"})
    assert not decision.allow
    assert key in decision.reason


def test_policy_an_adapter_without_its_own_names_still_protects_the_repository(ws: Path):
    policy = WorkspacePolicy(ws)
    assert not policy.decide("Write", {"file_path": ".git/hooks/pre-commit", "content": "x"}).allow
    assert policy.decide("Write", {"file_path": ".claude/notes.md", "content": "x"}).allow


def test_adapter_contract_a_turn_that_ends_without_the_provider_reporting_its_configuration_is_unmediated(
    tmp_path: Path, ws: Path
):
    _, outcome = run_scenario(tmp_path, ws, {"no_init": True, "steps": [{"result": {}}]})
    assert outcome.stop_reason == "unmediated"
    assert "never reported its configuration" in outcome.detail


def test_adapter_contract_a_turn_after_a_reported_configuration_is_still_completed(
    tmp_path: Path, ws: Path
):
    _, outcome = run_scenario(tmp_path, ws, {"steps": [{"result": {}}]})
    assert outcome.stop_reason == "completed"
