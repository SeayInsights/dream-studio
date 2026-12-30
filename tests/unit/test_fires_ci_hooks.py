"""Fires-test for the `flake8` hook of `.pre-commit-config.yaml`.

The hook runs `flake8` over the staged files with the repository's own `.flake8`, and pre-commit
refuses the commit on flake8's exit status. The hook's tool is the third party's; what this
repository owns is the configuration it reads. The test copies that configuration into a
temporary tree, plants a finding the configuration must not ignore, and runs flake8 the way the
hook does (the staged file names as arguments, the working directory as the root).
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _flake8(root: Path, *files: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "flake8", *files],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )


def test_flake8_hook_exits_one_for_an_unused_import_under_the_repository_config(tmp_path):
    shutil.copy(REPO / ".flake8", tmp_path / ".flake8")
    module = tmp_path / "core" / "planted.py"
    module.parent.mkdir()
    module.write_text("VALUE = 1\n", encoding="utf-8")
    done = _flake8(tmp_path, "core/planted.py")
    assert done.returncode == 0, done.stdout + done.stderr

    module.write_text("import os\n\nVALUE = 1\n", encoding="utf-8")
    done = _flake8(tmp_path, "core/planted.py")
    assert done.returncode == 1, done.stdout + done.stderr
    assert "core/planted.py:1:1: F401" in done.stdout.replace("\\", "/")
