"""One real Claude Code run through the Studio adapter. Machine-specific: it needs `claude` installed and signed in.

Marked install_check, so it is never collected by default and FAILS (never skips) when `claude` is absent. It spends a
few tenths of a cent of the operator's account on a small model. Run it on purpose:

    py -m pytest -m install_check tests/install_checks/test_verified_run_claude_real.py

What it proves about the real CLI, not a scripted stand-in: the init line reports the tool set and permission mode the
mediation check relies on, a file edit reaches Studio's policy as a permission request and is answered there, and the
edit lands in the run's own clone while the target repository's branch stays where it was.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from core.verified_runs.isolation import capture, create_run_workspace
from core.verified_runs.providers.base import (
    DEFAULT_ALLOWED_TOOLS,
    RunSpec,
    WorkspacePolicy,
    run_mediated,
)
from core.verified_runs.providers.claude_code import ClaudeCodeAdapter

pytestmark = pytest.mark.install_check


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return done.stdout.strip()


def test_real_claude_edit_is_mediated_by_studio_policy(tmp_path):
    assert shutil.which(
        "claude"
    ), "claude is not installed on this machine: this check fails rather than skips"

    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q", "-b", "main")
    (target / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    _git(target, "add", "-A")
    _git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    base_tip = _git(target, "rev-parse", "main")
    ws = create_run_workspace(target, tmp_path / "runs", "real1", target_branch="main")

    spec = RunSpec(
        prompt="app.py has a function add that subtracts. Fix it so it adds. Edit only app.py, then reply DONE.",
        workspace=ws.path,
        model="haiku",
        timeout_s=180,
    )
    outcome = run_mediated(ClaudeCodeAdapter(), spec, WorkspacePolicy(ws.path))

    assert outcome.stop_reason == "completed", outcome.detail
    # The init line the mediation check read: default permission mode, exactly the allowed tools, no MCP servers.
    assert outcome.permission_mode == "default"
    assert outcome.tools_exposed, "the provider did not report its tool set"
    assert set(outcome.tools_exposed) <= set(DEFAULT_ALLOWED_TOOLS)
    assert outcome.provider_version

    answered = [e for e in outcome.events if e.kind == "approval_answered"]
    assert answered, "the edit never reached the Studio policy"
    assert all(e.data["decided_by"] == "studio_policy" for e in answered)
    assert any(e.data["tool"] == "Edit" and e.data["allow"] for e in answered)

    cap = capture(ws)
    assert cap.changed_files == ("app.py",)
    assert "a + b" in (ws.path / "app.py").read_text(encoding="utf-8")
    # The target branch did not move: only promotion moves it.
    assert _git(target, "rev-parse", "main") == base_tip
    assert outcome.usage.input_tokens is not None


def test_real_claude_task_through_the_session_driver_is_judged_from_its_own_record(tmp_path):
    """A whole managed task with the real CLI: contract-free, one check, one attempt, a small model.

    What it proves: the record and the review are produced from a real run's evidence, the check ran on the tree
    the agent left, and the verdict is read from the record. It does not prove the agent's code is correct, and it
    does not prove anything about a task of realistic size.
    """
    assert shutil.which(
        "claude"
    ), "claude is not installed on this machine: this check fails rather than skips"
    from core.verified_runs.check_runner import pytest_argv
    from core.verified_runs.duplicates import Registry
    from core.verified_runs.evidence import read_record
    from core.verified_runs.session import CheckSpec, TaskSpec, run_verified_task
    from core.verified_runs.task_loop import TaskBudget

    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q", "-b", "main")
    (target / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (target / "test_app.py").write_text(
        "from app import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8"
    )
    _git(target, "add", "-A")
    _git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    tip = _git(target, "rev-parse", "main")

    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec(
            "test_app.py fails because add in app.py subtracts. Fix app.py only, then reply DONE.",
            checks=[CheckSpec("add-test", tuple(pytest_argv("test_app.py")), ("app.py::add",))],
            budget=TaskBudget(max_attempts=2, max_estimated_usd=0.25, attempt_timeout_s=240),
            model="haiku",
            require_contracts=False,
        ),
        ClaudeCodeAdapter(),
        registry=Registry(tmp_path / "registry.db"),
        run_id="real-task",
    )

    record = read_record(result.record_path)
    assert record.status == "complete" and record.chain.ok
    gates = {g.name: g for g in result.verdict.gates}
    assert gates["provider_run"].state == "pass", gates["provider_run"].detail
    assert gates["checks"].state == "pass", gates["checks"].detail
    assert result.verdict.outcome == "PASS", result.verdict.summary()
    assert _git(target, "rev-parse", "main") == tip, "nothing promoted without being asked"
    assert (
        result.view.spend["billed_usd"] is None
    ), "the CLI reports a list-price figure, not a bill"
    decisions = [e["payload"] for e in record.entries if e["kind"] == "approval"]
    assert decisions and all(d["decided_by"] == "studio_policy" for d in decisions)
    assert any(d["tool"] == "Edit" and d["allow"] for d in decisions)
