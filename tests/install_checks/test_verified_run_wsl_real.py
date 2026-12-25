"""Opt-in boundary probe against the installed WSL Ubuntu distribution."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from core.verified_runs.protected_checks import IsolationUnavailable
from core.verified_runs.wsl_boundary import BOUNDARY_PROBE
from core.verified_runs.wsl_sandbox import (
    WslProviderSandbox,
    _linux_path,
    _sandbox_prefix,
    _wsl,
)

pytestmark = [
    pytest.mark.install_check,
    pytest.mark.skipif(
        os.name != "nt" or os.environ.get("DS_RUN_WSL_REAL") != "1",
        reason="requires an operator-requested live WSL bubblewrap check",
    ),
]


def test_wsl_provider_sees_only_staged_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "run"
    workspace.mkdir()
    (workspace / "app.py").write_text("original\n", encoding="utf-8")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("protected\n", encoding="utf-8")
    script = (
        "from pathlib import Path; "
        "assert not Path('/mnt/c').exists(); "
        "assert not Path('/workspace/.git').exists(); "
        "assert __import__('os').environ['ANTHROPIC_API_KEY'] == 'local-test-only'; "
        "Path('/workspace/app.py').write_text('changed\\n'); "
        "Path('/workspace/new.py').write_text('new\\n'); "
        "print('isolated')"
    )
    command = ("/usr/bin/python3", "-c", script)
    sandbox = WslProviderSandbox(workspace, command, {"ANTHROPIC_API_KEY": "local-test-only"})
    process = sandbox.start()
    stdout, stderr = process.communicate(timeout=30)
    assert process.returncode == 0, stderr
    assert "isolated" in stdout
    sandbox.finish(import_files=True)
    assert (workspace / "app.py").read_text(encoding="utf-8") == "changed\n"
    assert (workspace / "new.py").read_text(encoding="utf-8") == "new\n"
    assert (workspace / ".git" / "config").read_text(encoding="utf-8") == "protected\n"


def test_provider_boundary_rejects_drive_alias_under_linux_system_path() -> None:
    with tempfile.TemporaryDirectory(prefix="studio-wsl-alias-") as root:
        stage = _linux_path("Ubuntu", Path(root))
        result = subprocess.run(
            _wsl(
                "Ubuntu",
                *_sandbox_prefix(stage, {}),
                "--ro-bind",
                stage,
                "/usr/local/share",
                "--",
                "/usr/bin/python3",
                "-c",
                BOUNDARY_PROBE,
            ),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    assert result.returncode != 0
    assert not result.stderr.strip(), result.stderr


def test_linux_claude_binary_is_visible_inside_sandbox(tmp_path: Path) -> None:
    workspace = tmp_path / "run"
    workspace.mkdir()
    sandbox = WslProviderSandbox(workspace, ("claude", "--version"))
    process = sandbox.start()
    stdout, stderr = process.communicate(timeout=30)
    sandbox.finish(import_files=False)
    assert process.returncode == 0 and "Claude Code" in stdout, stderr


def test_wsl_drvfs_alias_cannot_import_protected_metadata(tmp_path: Path) -> None:
    workspace = tmp_path / "run"
    workspace.mkdir()
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("protected\n", encoding="utf-8")
    command = (
        "/usr/bin/python3",
        "-c",
        "from pathlib import Path; Path('/workspace/.git.').mkdir()",
    )
    sandbox = WslProviderSandbox(workspace, command, {"ANTHROPIC_API_KEY": "local-test-only"})
    process = sandbox.start()
    assert sandbox._temp is not None
    stage_root = Path(sandbox._temp.name)
    _stdout, stderr = process.communicate(timeout=30)
    assert process.returncode == 0, stderr
    with pytest.raises(IsolationUnavailable, match="forbidden path"):
        sandbox.finish(import_files=True)
    assert (workspace / ".git" / "config").read_text(encoding="utf-8") == "protected\n"
    assert not stage_root.exists()
