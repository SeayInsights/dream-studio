"""Opt-in boundary probe against the installed WSL Ubuntu distribution."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from core.verified_runs.wsl_sandbox import WslProviderSandbox

pytestmark = pytest.mark.skipif(
    os.name != "nt" or os.environ.get("DS_RUN_WSL_REAL") != "1",
    reason="requires an operator-requested live WSL bubblewrap check",
)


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
