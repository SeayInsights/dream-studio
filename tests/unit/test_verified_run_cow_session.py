"""The fast-clone choice reaches the run and is recorded (work order 7a4669cb, task 2c4a08fb).

The reflink itself is stood in for by an independent-copy function, so this runs on any file system; the real reflink is
exercised in tests/unit/test_verified_run_isolation.py where ``DS_REFLINK_TEST_DIR`` names a reflink-capable folder.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.verified_runs import isolation
from core.verified_runs.evidence import read_record
from core.verified_runs.providers.claude_code import ClaudeCodeAdapter
from core.verified_runs.session import TaskSpec, run_verified_task
from core.verified_runs.task_loop import TaskBudget
from tests.unit.test_verified_run_isolation import _copy_objects

FAKE = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "verified_runs" / "fake_claude.py"
)


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def _run(tmp_path: Path, **spec):
    target = tmp_path / "target"
    target.mkdir()
    for args in (["init", "-q", "-b", "main"],):
        subprocess.run(["git", *args], cwd=target, check=True, capture_output=True)
    (target / "README.md").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=target, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base"],
        cwd=target,
        check=True,
        capture_output=True,
    )
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"steps": [{"result": {}}]}), encoding="utf-8")
    adapter = ClaudeCodeAdapter(
        executable=(sys.executable, str(FAKE), str(scenario)), host_fixture=True
    )
    return run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("do it", budget=TaskBudget(max_attempts=1), require_contracts=False, **spec),
        adapter,
        run_id="fast",
    )


def _clone_method(result) -> str:
    return read_record(result.record_path).payloads("request")[0]["clone_method"]


def test_a_task_asking_for_the_fast_clone_gets_it_and_the_record_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(isolation, "reflink_tree", _copy_objects)
    result = _run(tmp_path, fast_clone=True)
    assert result.workspace.clone_method == "reflink" and _clone_method(result) == "reflink"


def test_a_task_that_does_not_ask_gets_the_ordinary_clone(tmp_path, monkeypatch):
    def boom(src, dst):
        raise AssertionError("the fast path ran without being asked for")

    monkeypatch.setattr(isolation, "reflink_tree", boom)
    result = _run(tmp_path)
    assert result.workspace.clone_method == "clone" and _clone_method(result) == "clone"
