"""Live Docker probe for the provider process boundary and validated import."""

from __future__ import annotations

import shutil
import json
from pathlib import Path

import pytest

from core.verified_runs.provider_container import ProviderContainer
from core.verified_runs.protected_checks import IsolationUnavailable
from core.verified_runs.providers.base import RunSpec, WorkspacePolicy, run_mediated
from core.verified_runs.providers.claude_code import ClaudeCodeAdapter

pytestmark = pytest.mark.install_check


def test_provider_cannot_reach_host_authority_and_imports_only_workspace_files(tmp_path):
    assert shutil.which("docker"), "Docker is required for the provider boundary"
    host = tmp_path / "host"
    host.mkdir()
    sentinel = host / "sentinel.txt"
    sentinel.write_text("owner authority", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("old\n", encoding="utf-8")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("owner config", encoding="utf-8")
    script = (
        "from pathlib import Path; "
        "w=Path('/workspace'); "
        "print('host_readable=' + str(Path('/host/sentinel.txt').exists()), flush=True); "
        "print('git_visible=' + str((w/'.git/config').exists()), flush=True); "
        "(w/'app.py').write_text('new\\n'); "
        "(w/'added.py').write_text('added\\n')"
    )
    runner = ProviderContainer(workspace, "python:3.12-slim", ("python", "-c", script), {})
    try:
        proc = runner.start()
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, stderr
        assert "host_readable=False" in stdout
        assert "git_visible=False" in stdout
        runner.finish(import_files=True)
    finally:
        runner.finish(import_files=False)
    assert sentinel.read_text(encoding="utf-8") == "owner authority"
    assert (workspace / ".git" / "config").read_text(encoding="utf-8") == "owner config"
    assert (workspace / "app.py").read_text(encoding="utf-8") == "new\n"
    assert (workspace / "added.py").read_text(encoding="utf-8") == "added\n"


def test_claude_adapter_mediates_container_paths_and_imports_edit(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("old\n", encoding="utf-8")
    fake = Path(__file__).resolve().parents[1] / "fixtures" / "verified_runs" / "fake_claude.py"
    shutil.copyfile(fake, workspace / "fake_claude.py")
    scenario = {
        "steps": [
            {
                "request": {
                    "id": "r1",
                    "tool": "Write",
                    "input": {"file_path": "/workspace/app.py"},
                },
                "on_allow": [{"write": {"path": "/workspace/app.py", "text": "new\n"}}],
            },
            {"result": {}},
        ]
    }
    (workspace / "scenario.json").write_text(json.dumps(scenario), encoding="utf-8")
    adapter = ClaudeCodeAdapter(
        executable=("python", "fake_claude.py", "scenario.json"),
        container_image="python:3.12-slim",
    )
    outcome = run_mediated(
        adapter, RunSpec("edit app.py", workspace, timeout_s=30), WorkspacePolicy(workspace)
    )
    assert outcome.stop_reason == "completed", outcome.detail
    assert outcome.isolation == "docker-no-mount"
    assert (workspace / "app.py").read_text(encoding="utf-8") == "new\n"
    approved = [event for event in outcome.events if event.kind == "approval_answered"]
    assert len(approved) == 1 and approved[0].data["allow"] is True


def test_provider_control_file_blocks_all_output_import(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("old\n", encoding="utf-8")
    script = (
        "from pathlib import Path; w=Path('/workspace'); "
        "(w/'app.py').write_text('new\\n'); "
        "(w/'.git').mkdir(); (w/'.git/config').write_text('forged')"
    )
    runner = ProviderContainer(workspace, "python:3.12-slim", ("python", "-c", script), {})
    try:
        proc = runner.start()
        _, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, stderr
        with pytest.raises(IsolationUnavailable, match="forbidden path"):
            runner.finish(import_files=True)
    finally:
        runner.finish(import_files=False)
    assert (workspace / "app.py").read_text(encoding="utf-8") == "old\n"
    assert not (workspace / ".git").exists()
