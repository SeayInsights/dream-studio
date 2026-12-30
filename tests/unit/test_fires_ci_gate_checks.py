"""Fires-test for the `test` check of `interfaces/cli/ci_gate.py` (`CHECKS`).

Full CI reads the exit status of `ci_gate.main()` and the `passed` flag `run_check` records. The
real `test` command runs the whole suite, so the planted test replaces only the target of that
command (`tests/`); the interpreter, `-m pytest`, `-q`, the isolated environment, the result
parsing and the exit status are the real ones. The child pytest gets the planted directory as its
`--rootdir`: without one it takes the common ancestor of its arguments, the user's whole temporary
area, and lists every entry of it while collecting, so another process deleting a file there at
that moment fails the collection (seen in a full pre-push: FileNotFoundError after 27 s).

The planted file lives in a directory of its own (`tempfile`), not under pytest's `tmp_path`: the
check starts a second pytest, and a session that starts while this one runs prunes the base
temporary directories of older sessions.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from interfaces.cli import ci_gate


def test_ci_gate_test_check_exits_one_and_names_the_test_for_a_planted_failing_test(
    monkeypatch, capsys
):
    command = next(list(c) for n, c in ci_gate.CHECKS if n == "test")
    assert command[-2:] == ["tests/", "-q"], f"the test check changed shape: {command}"
    with tempfile.TemporaryDirectory(prefix="ci-gate-planted-") as directory:
        planted = Path(directory) / "test_planted.py"
        planted.write_text("def test_planted():\n    assert 1 == 2\n", encoding="utf-8")
        monkeypatch.setattr(
            ci_gate,
            "CHECKS",
            [
                (
                    n,
                    (
                        [*command[:-2], "--rootdir", directory, str(planted), "-q"]
                        if n == "test"
                        else c
                    ),
                )
                for n, c in ci_gate.CHECKS
            ],
        )
        with pytest.raises(SystemExit) as failed:
            ci_gate.main(["--only", "test"])
    assert failed.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "fail"
    (check,) = report["checks"]
    assert check["name"] == "test" and check["passed"] is False
    assert any(
        node.endswith("test_planted.py::test_planted") for node in check["failing_tests"]
    ), check["output"]
