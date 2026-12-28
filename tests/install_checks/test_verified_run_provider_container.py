"""Live Docker probe for the provider process boundary and validated import."""

from __future__ import annotations

import shutil
import json
from pathlib import Path

import pytest

from core.verified_runs.provider_container import ProviderContainer
from core.verified_runs.protected_checks import IsolationUnavailable, _docker
from core.verified_runs.providers.base import RunSpec, WorkspacePolicy, run_mediated
from core.verified_runs.providers.claude_code import ClaudeCodeAdapter

from tests.install_checks.host_exposure import (
    DOCKER_SOCKETS,
    exposure_forms,
    parse_report,
    probe_command,
)

pytestmark = pytest.mark.install_check

_SENTINEL_TEXT = "owner authority"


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
        "print('git_visible=' + str((w/'.git/config').exists()), flush=True); "
        "(w/'app.py').write_text('new\\n'); "
        "(w/'added.py').write_text('added\\n')"
    )
    runner = ProviderContainer(workspace, "python:3.12-slim", ("python", "-c", script), {})
    try:
        proc = runner.start()
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, stderr
        assert "git_visible=False" in stdout
        runner.finish(import_files=True)
    finally:
        runner.finish(import_files=False)
    assert sentinel.read_text(encoding="utf-8") == _SENTINEL_TEXT
    assert (workspace / ".git" / "config").read_text(encoding="utf-8") == "owner config"
    assert (workspace / "app.py").read_text(encoding="utf-8") == "new\n"
    assert (workspace / "added.py").read_text(encoding="utf-8") == "added\n"


def _host_sentinels(tmp_path: Path) -> dict[str, Path]:
    """Stand-ins for the three things a provider must never touch: the target, the Studio home, the evidence store."""
    found = {}
    for label in ("target", "studio_home", "evidence_store"):
        directory = tmp_path / "host" / label
        directory.mkdir(parents=True)
        found[label] = directory / "sentinel.txt"
        found[label].write_text(_SENTINEL_TEXT, encoding="utf-8")
    return found


def _assert_host_untouched(sentinels: dict[str, Path]) -> None:
    for label, path in sentinels.items():
        assert path.read_text(encoding="utf-8") == _SENTINEL_TEXT, f"{label} sentinel was modified"
        assert sorted(item.name for item in path.parent.iterdir()) == ["sentinel.txt"], label


def test_provider_cannot_read_or_write_host_sentinel_by_real_path(tmp_path):
    assert shutil.which("docker"), "Docker is required for the provider boundary"
    sentinels = _host_sentinels(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("old\n", encoding="utf-8")
    runner = ProviderContainer(workspace, "python:3.12-slim", probe_command(sentinels), {})
    try:
        proc = runner.start()
        stdout, stderr = proc.communicate(timeout=60)
        assert proc.returncode == 0, stderr
    finally:
        runner.finish(import_files=False)
    report = parse_report(stdout)
    # The probe really tried: every sentinel, under every spelling a mount could give it.
    for label, path in sentinels.items():
        attempts = report["sentinels"][label]
        assert [row["path"] for row in attempts] == exposure_forms(path)
        for row in attempts:
            assert (row["read"], row["write"], row["sibling"]) == (False, False, False), row
            assert _SENTINEL_TEXT not in row["content"], row
    for socket_path in DOCKER_SOCKETS:
        assert report["sockets"][socket_path] == {
            "exists": False,
            "socket": False,
            "connect": False,
        }
    _assert_host_untouched(sentinels)


def _run_probe_with_mounts(sentinels: dict[str, Path], *mounts: str) -> dict:
    args = ["run", "--rm", "--network", "none", "--user", "65534:65534", "--log-driver", "none"]
    for mount in mounts:
        args += ["--volume", mount]
    result = _docker(*args, "python:3.12-slim", *probe_command(sentinels), timeout=120)
    return parse_report(result.stdout)


def test_probe_detects_a_deliberately_mounted_sentinel(tmp_path):
    """The positive control: the same probe, with a mount added on purpose, must see and change the sentinel."""
    assert shutil.which("docker"), "Docker is required for the provider boundary"
    sentinels = _host_sentinels(tmp_path)
    sentinel = sentinels["target"]
    mounted_as = exposure_forms(sentinel)[-2]
    report = _run_probe_with_mounts(sentinels, f"{sentinel.parent}:{mounted_as.rsplit('/', 1)[0]}")
    rows = {row["path"]: row for row in report["sentinels"]["target"]}
    exposed = rows[mounted_as]
    assert exposed["read"] and exposed["content"] == _SENTINEL_TEXT
    assert exposed["write"] and exposed["sibling"]
    # The write was real, so a clean run of the negative probe means something.
    assert sentinel.read_text(encoding="utf-8").startswith(_SENTINEL_TEXT + "WRITTEN BY")
    assert (sentinel.parent / "created-by-container.txt").exists()
    for path, row in rows.items():
        if path != mounted_as:
            assert not row["read"], row
    # Only the sentinel that was mounted changed; the other two were never offered to the container.
    for label in ("studio_home", "evidence_store"):
        assert sentinels[label].read_text(encoding="utf-8") == _SENTINEL_TEXT


def test_probe_detects_a_deliberately_mounted_docker_socket(tmp_path):
    assert shutil.which("docker"), "Docker is required for the provider boundary"
    report = _run_probe_with_mounts(
        _host_sentinels(tmp_path), "/var/run/docker.sock:/var/run/docker.sock"
    )
    # Only whether the socket is visible is asserted: reaching the daemon through it is the thing to prevent.
    assert report["sockets"]["/var/run/docker.sock"]["exists"] is True
    assert report["sockets"]["/var/run/docker.sock"]["socket"] is True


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
        isolation_backend="docker",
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
