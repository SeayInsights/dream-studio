"""Fires-test: a test launched from another directory still starts in the repository root.

Rule ``a-test-starts-in-the-repository-root-wherever-pytest-was-launched``. The guard is the
autouse fixture ``tests_run_from_the_repository_root`` in ``tests/conftest.py``. The violation
planted here is the launch itself: a real pytest, in a subprocess, started from a directory that
is not the repository. ``_PLUGIN_ROOT`` is derived from conftest's own location, so a copy of
conftest placed in a throwaway ``session`` tree pins THAT tree as the "repository root" -- the
subject test then reports where it actually started, and the run must end with it in the root
and not in the launch directory. Remove the fixture and the subject's working directory is the
launch directory, so this fails.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_SUBJECT = """
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_starts_in_the_root_not_where_pytest_was_launched():
    assert os.path.samefile(os.getcwd(), ROOT), (
        f"started in {os.getcwd()!r}, not in the root {str(ROOT)!r}"
    )
"""


def test_a_test_launched_from_another_directory_starts_in_the_repository_root(tmp_path):
    session = tmp_path / "session"
    tests = session / "tests"
    tests.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "tests" / "conftest.py", tests / "conftest.py")
    (tests / "__init__.py").write_text("", encoding="utf-8")
    (tests / "test_subject.py").write_text(_SUBJECT, encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    env = {k: v for k, v in os.environ.items() if not k.startswith(("DREAM_STUDIO_", "DS_"))}
    env.pop("PYTEST_CURRENT_TEST", None)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--color=no",
            "-v",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(session),
            str(tests),
        ],
        cwd=str(elsewhere),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    out = re.sub(r"\x1b\[[0-9;]*m", "", proc.stdout + proc.stderr)
    assert "test_starts_in_the_root_not_where_pytest_was_launched PASSED" in out, out[-3000:]
    assert proc.returncode == 0, out[-3000:]
