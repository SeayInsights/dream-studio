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
