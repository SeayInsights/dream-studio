"""Fires-tests for `a-security-pattern-is-found-by-parsing`: a finding BLOCKS the gate.

The rule's second half is that a finding blocks the push. The detector tests call the scanner on
constructed strings; these run the gate's own entry point (``main``, the exit status the
pre-push manifest reads) against a throwaway git repository that holds the shape the old regex
could not see -- a black-formatted multi-line ``subprocess.run(..., shell=True)`` -- and expect a
non-zero exit that names the file.
"""

from __future__ import annotations

import pytest

from core.gates import security_scan
from tests.helpers.git_repo import commit, init_repo, requires_git

#: What black emits for any multi-argument call: the token and the keyword on different lines.
MULTILINE_SHELL_TRUE = "import subprocess\nsubprocess.run(\n    cmd,\n    shell=True,\n)\n"
CLEAN = "import subprocess\nsubprocess.run(\n    cmd,\n    shell=False,\n)\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv("DREAM_STUDIO_BASE_REF", raising=False)
    root = init_repo(tmp_path / "repo")
    commit(root, "baseline", files={"README.txt": "x\n"})
    return root


@requires_git
def test_the_gate_exits_nonzero_and_names_a_new_file_with_a_multiline_shell_true(repo, capsys):
    (repo / "app").mkdir()
    (repo / "app" / "danger.py").write_text(MULTILINE_SHELL_TRUE, encoding="utf-8")

    code = security_scan.main(["--repo-root", str(repo)])

    captured = capsys.readouterr()
    assert code == 1, "a planted shell=True finding did not fail the gate"
    assert "app/danger.py" in captured.out
    assert "shell=True" in captured.out
    assert "FAILED" in captured.err


@requires_git
def test_the_gate_exits_nonzero_for_a_credential_in_a_valid_python_file(repo, capsys):
    """Format patterns must run on parseable Python too: that was the fail-open the first
    parsing cut introduced."""
    # security-scan: a fabricated credential, the input the gate under test must refuse.
    planted = 'import os\npassword = "hunter2hunter2"\n'
    (repo / "settings.py").write_text(planted, encoding="utf-8")

    code = security_scan.main(["--repo-root", str(repo)])

    captured = capsys.readouterr()
    assert code == 1
    assert "settings.py" in captured.out
    assert "hardcoded credential" in captured.out


@requires_git
def test_the_gate_passes_the_same_tree_without_the_planted_finding(repo, capsys):
    """Negative control: the refusals above are the plant's doing, not a gate that fails every
    tree it is pointed at."""
    (repo / "app").mkdir()
    (repo / "app" / "safe.py").write_text(CLEAN, encoding="utf-8")

    code = security_scan.main(["--repo-root", str(repo)])

    assert code == 0
    assert "OK" in capsys.readouterr().out
