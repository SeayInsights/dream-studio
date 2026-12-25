"""Checks selected for WSL must use the isolated Linux snapshot or fail closed."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from core.verified_runs.protected_checks import IsolationUnavailable
from core.verified_runs.wsl_checks import _bwrap, run_isolated_wsl


def test_check_boundary_declares_read_only_and_no_network() -> None:
    """Live behavior is exercised by test_wsl_check_cannot_see_windows_mount_or_network."""
    args = _bwrap("/mnt/c/stage", ("python", "-c", "print(1)"))
    assert "--unshare-all" in args
    assert "--share-net" not in args
    stage_index = args.index("--ro-bind", args.index("--tmpfs"))
    assert args[stage_index + 1] == "/mnt/c/stage"
    assert args[stage_index + 2] == "/workspace"
    assert "/mnt/c" not in args


def test_missing_wsl_boundary_does_not_run_check(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "test_ok.py").write_text("assert True\n", encoding="utf-8")
    monkeypatch.setattr("core.verified_runs.wsl_checks._linux_path", lambda *_: "/mnt/c/stage")
    monkeypatch.setattr("core.verified_runs.wsl_checks._wsl", lambda _d, *a: ["wsl", *a])
    started: list[list[str]] = []

    def failed_probe(argv, **_kwargs):
        started.append(argv)
        return subprocess.CompletedProcess(argv, 1)

    def forbidden_check(_argv, _timeout_s, _max_output, output_observer=None):
        pytest.fail("an uncontained check started")

    monkeypatch.setattr("core.verified_runs.wsl_checks.subprocess.run", failed_probe)
    monkeypatch.setattr(
        "core.verified_runs.wsl_checks._run_wsl_bounded",
        forbidden_check,
    )
    with pytest.raises(IsolationUnavailable, match="did not prove"):
        run_isolated_wsl(workspace, ("python", "-c", "print(1)"))
    assert len(started) == 1


@pytest.mark.parametrize("target", ["/workspace/../owner.py", "/workspace/..\\owner.py"])
def test_extra_check_file_cannot_escape_snapshot(tmp_path: Path, target: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    owner_file = tmp_path / "owner.py"
    owner_file.write_text("assert True\n", encoding="utf-8")
    with pytest.raises(IsolationUnavailable, match="invalid source or target"):
        run_isolated_wsl(
            workspace,
            ("python", "-c", "print(1)"),
            extra_files={owner_file: target},
        )
