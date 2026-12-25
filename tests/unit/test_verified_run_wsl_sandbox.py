"""The WSL provider boundary stages only the run workspace and imports checked output."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from core.verified_runs.protected_checks import IsolationUnavailable
from core.verified_runs.wsl_sandbox import (
    WslProviderSandbox,
    _sandbox_args,
    _validate_output,
)


def test_boundary_hides_windows_mount() -> None:
    args = _sandbox_args(
        "/mnt/c/Users/operator/AppData/Local/Temp/stage/workspace",
        ("/usr/bin/python3", "-c", "print('ready')"),
        {},
    )
    assert "--unshare-all" in args and "--die-with-parent" in args
    assert args[args.index("--bind") + 1 : args.index("--bind") + 3] == [
        "/mnt/c/Users/operator/AppData/Local/Temp/stage/workspace",
        "/workspace",
    ]
    assert not any(part == "/mnt/c" for part in args)
    assert args[args.index("--clearenv") + 1 : args.index("--clearenv") + 4] == [
        "--setenv",
        "HOME",
        "/tmp",
    ]
    with pytest.raises(IsolationUnavailable, match="environment values"):
        _sandbox_args("/mnt/c/stage", ("/usr/bin/true",), {"ANTHROPIC_API_KEY": "secret"})


def test_staged_workspace_round_trip(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "run"
    workspace.mkdir()
    (workspace / "app.py").write_text("before\n", encoding="utf-8")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("protected\n", encoding="utf-8")
    commands: list[list[str]] = []

    class Process:
        returncode = 0

        def poll(self) -> int:
            return 0

    monkeypatch.setattr("core.verified_runs.wsl_sandbox._wsl", lambda _d, *a: ["wsl", *a])
    monkeypatch.setattr("core.verified_runs.wsl_sandbox._linux_path", lambda *_: "/mnt/c/stage")
    monkeypatch.setattr(
        "core.verified_runs.wsl_sandbox.subprocess.run",
        lambda argv, **_: (commands.append(argv) or subprocess.CompletedProcess(argv, 0)),
    )
    monkeypatch.setattr(
        "core.verified_runs.wsl_sandbox.subprocess.Popen",
        lambda argv, **_: (commands.append(argv) or Process()),
    )
    sandbox = WslProviderSandbox(
        workspace,
        ("/usr/bin/python3", "-c", "print(1)"),
        {"ANTHROPIC_API_KEY": "test-secret-value"},
    )
    assert sandbox.start().poll() == 0
    assert sandbox._stage is not None
    assert not (sandbox._stage / ".git").exists()
    (sandbox._stage / "app.py").write_text("after\n", encoding="utf-8")
    (sandbox._stage / "new.py").write_text("added\n", encoding="utf-8")
    sandbox.finish(import_files=True)
    assert (workspace / "app.py").read_text(encoding="utf-8") == "after\n"
    assert (workspace / "new.py").read_text(encoding="utf-8") == "added\n"
    assert (workspace / ".git" / "config").read_text(encoding="utf-8") == "protected\n"
    assert any("--unshare-all" in argv for argv in commands)
    assert all("test-secret-value" not in " ".join(argv) for argv in commands)
    assert any("/opt/dream-studio-provider" in argv for argv in commands)
    assert not (workspace / "provider-env.json").exists()


def test_forbidden_output_cannot_reach_run_workspace(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / ".git").mkdir()
    (stage / ".git" / "config").write_text("malicious\n", encoding="utf-8")
    with pytest.raises(IsolationUnavailable, match="forbidden path"):
        _validate_output(stage)


def test_windows_alias_of_protected_path_is_refused(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / ".git.").mkdir()
    with pytest.raises(IsolationUnavailable, match="forbidden path"):
        _validate_output(stage)


def test_invalid_provider_command_fails_before_process_start() -> None:
    with pytest.raises(IsolationUnavailable, match="UTF-8"):
        _sandbox_args("/mnt/c/stage", ("/usr/bin/python3", "\ud800"), {})


def test_output_symlink_is_refused(tmp_path: Path) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    try:
        (stage / "link").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("this Windows user cannot create symlinks")
    with pytest.raises(IsolationUnavailable, match="link or special"):
        _validate_output(stage)
