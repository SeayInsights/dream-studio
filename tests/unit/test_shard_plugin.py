"""Full CI runs the suite as slices on separate runners; none may fall out of every slice.

A test that belongs to no shard is a test that never runs, and nothing reports it. These tests
pin the three places that could let that happen: the assignment (every file owned once), the
pytest hook that applies it, and the workflow that runs the slices and must go red when one fails.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from core.gates import shard_plugin
from core.gates.shard_plugin import (
    ENV_VAR,
    assign_shards,
    file_weights,
    parse_shard,
    pytest_collection_modifyitems,
    shard_of,
)
from interfaces.cli.ci_gate import CHECKS, select_checks

_REPO = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO / ".github" / "workflows" / "full-ci.yml"
_CI_GATE = _REPO / "interfaces" / "cli" / "ci_gate.py"


# --------------------------------------------------------------------------- parse_shard


@pytest.mark.parametrize("spec", ["1/1", "1/6", "6/6", " 3/6 "])
def test_a_well_formed_shard_parses(spec: str) -> None:
    index, count = parse_shard(spec)
    assert 1 <= index <= count


@pytest.mark.parametrize("spec", ["", "0/6", "7/6", "1/0", "x", "1", "1/2/3", "-1/6", "1.5/6"])
def test_a_malformed_shard_is_refused(spec: str) -> None:
    with pytest.raises(ValueError):
        parse_shard(spec)


# --------------------------------------------------------------------------- the assignment


@pytest.mark.parametrize("count", [1, 2, 3, 6, 8, 12])
def test_every_real_test_file_is_owned_by_exactly_one_shard(count: int) -> None:
    weights = file_weights()
    assert (
        weights
    ), "no test files found under tests/ -- the weighting is looking in the wrong place"

    assignment = assign_shards(weights, count)

    assert set(assignment) == set(weights), "a test file was left out of the assignment"
    assert set(assignment.values()) <= set(
        range(count)
    ), "a file was assigned to a shard that is not run"
    owned = [[rel for rel, shard in assignment.items() if shard == s] for s in range(count)]
    assert sum(len(files) for files in owned) == len(weights), "a file is owned by two shards"
    assert all(
        owned
    ), f"with {count} shards at least one shard owns no file, so a runner would run nothing"


def test_the_assignment_is_a_pure_function_of_the_files_and_the_count() -> None:
    weights = file_weights()
    assert assign_shards(weights, 6) == assign_shards(dict(reversed(list(weights.items()))), 6)


def test_a_file_the_weighting_never_saw_still_lands_in_a_real_shard() -> None:
    assignment = assign_shards({"tests/unit/test_a.py": 10}, 6)
    for rel in ("tests/unit/test_new_file.py", "tests/odd/test_x_test.py", "tests/zzz/test_q.py"):
        assert 0 <= shard_of(rel, assignment, 6) < 6
    assert shard_of("tests/unit/test_new_file.py", assignment, 6) == shard_of(
        "tests/unit/test_new_file.py", assignment, 6
    )


def test_the_heaviest_files_are_spread_not_stacked() -> None:
    weights = {f"tests/unit/test_{i}.py": 1000 - i for i in range(6)}
    assert sorted(assign_shards(weights, 6).values()) == list(range(6))


# --------------------------------------------------------------------------- the pytest hook


def _items(rels: list[str]) -> list[SimpleNamespace]:
    return [SimpleNamespace(nodeid=f"{rel}::test_{n}") for rel in rels for n in range(3)]


def _run_hook(monkeypatch: pytest.MonkeyPatch, spec: str | None, items: list) -> list:
    if spec is None:
        monkeypatch.delenv(ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(ENV_VAR, spec)
    deselected: list = []
    config = SimpleNamespace(
        hook=SimpleNamespace(pytest_deselected=lambda items: deselected.extend(items))
    )
    working = list(items)
    pytest_collection_modifyitems(config, working)
    assert len(working) + len(deselected) == len(items), "an item vanished from both lists"
    return working


def test_the_slices_together_run_every_collected_test_exactly_once(monkeypatch) -> None:
    real = sorted(file_weights())
    # Real files, plus files the weighting cannot know about, plus a Windows-style separator.
    rels = real + ["tests/unit/test_not_on_disk_yet.py", "tests\\unit\\test_backslashed.py"]
    items = _items(rels)

    for count in (1, 2, 6):
        slices = [
            [i.nodeid for i in _run_hook(monkeypatch, f"{n}/{count}", items)]
            for n in range(1, count + 1)
        ]
        flat = [nodeid for part in slices for nodeid in part]
        assert sorted(flat) == sorted(i.nodeid for i in items), (
            f"with {count} shards the slices do not add up to the whole suite "
            f"(missing {len(items) - len(set(flat))}, duplicated {len(flat) - len(set(flat))})"
        )


def test_without_a_shard_nothing_is_deselected(monkeypatch) -> None:
    items = _items(sorted(file_weights())[:20])
    assert _run_hook(monkeypatch, None, items) == items


def test_a_malformed_shard_in_the_environment_stops_the_run_instead_of_running_everything(
    monkeypatch,
) -> None:
    monkeypatch.setenv(ENV_VAR, "9/6")
    config = SimpleNamespace(hook=SimpleNamespace(pytest_deselected=lambda items: None))
    with pytest.raises(pytest.UsageError):
        pytest_collection_modifyitems(config, _items(["tests/unit/test_a.py"]))


def test_the_plugin_is_importable_by_the_name_ci_gate_passes_to_pytest() -> None:
    import interfaces.cli.ci_gate as ci_gate

    assert ci_gate._SHARD_PLUGIN == shard_plugin.__name__


# --------------------------------------------------------------------------- ci_gate flags


def _names(selection) -> list[str]:
    return [name for name, _, _ in selection]


def test_with_no_flags_ci_gate_runs_every_check_exactly_as_before() -> None:
    selection = select_checks()
    assert _names(selection) == [name for name, _ in CHECKS]
    assert [cmd for _, cmd, _ in selection] == [cmd for _, cmd in CHECKS]
    assert all(env == {} for _, _, env in selection)


def test_only_test_and_skip_test_together_cover_every_check_once() -> None:
    only = _names(select_checks(only="test"))
    skipped = _names(select_checks(skip="test"))
    assert sorted(only + skipped) == sorted(name for name, _ in CHECKS)
    assert not set(only) & set(skipped)


def test_a_shard_adds_the_plugin_and_the_environment_to_the_test_check_only() -> None:
    selection = select_checks(only="test", shard="2/6")
    ((name, cmd, env),) = selection
    assert name == "test"
    assert cmd[-2:] == ["-p", shard_plugin.__name__]
    assert env == {ENV_VAR: "2/6"}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"only": "tests"},  # a typo must not select nothing and report green
        {"only": "test", "skip": "security"},
        {"only": ""},
        {"skip": ",".join(name for name, _ in CHECKS)},
        {"skip": "test", "shard": "1/2"},
        {"only": "test", "shard": "0/6"},
        {"only": "test", "shard": "x"},
    ],
)
def test_flags_that_would_run_nothing_or_the_wrong_thing_are_refused(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        select_checks(**kwargs)


def _run_ci_gate_as_the_workflow_does(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    """`python interfaces/cli/ci_gate.py ...` from a bare interpreter, as a runner starts it.

    sys.path[0] is then interfaces/cli, so `core` is importable only if the script puts the repo
    root there itself. `-S` drops site-packages (a developer's editable install would otherwise
    hide that), and PYTHONPATH is removed for the same reason. The first sharded Full CI run
    failed on six runners with `ModuleNotFoundError: No module named 'core'` because every
    other test imported ci_gate under pytest, where the repo root is already on the path.
    """
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    return subprocess.run(
        [sys.executable, "-S", str(_CI_GATE), *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def test_a_shard_can_be_selected_when_ci_gate_runs_as_a_script(tmp_path: Path) -> None:
    result = _run_ci_gate_as_the_workflow_does(
        tmp_path, "--only", "test", "--shard", "2/6", "--dry-run"
    )

    assert result.returncode == 0, result.stderr
    (check,) = json.loads(result.stdout)["checks"]
    assert check["name"] == "test"
    assert check["command"][-2:] == ["-p", shard_plugin.__name__]
    assert check["env"] == {ENV_VAR: "2/6"}


def test_the_gates_job_selection_works_when_ci_gate_runs_as_a_script(tmp_path: Path) -> None:
    result = _run_ci_gate_as_the_workflow_does(tmp_path, "--skip", "test", "--dry-run")

    assert result.returncode == 0, result.stderr
    names = [check["name"] for check in json.loads(result.stdout)["checks"]]
    assert names == [name for name, _ in CHECKS if name != "test"]


def test_a_bad_flag_exits_2_and_runs_nothing_when_ci_gate_runs_as_a_script(tmp_path: Path) -> None:
    for args in (("--only", "tests"), ("--only", "test", "--shard", "0/6")):
        result = _run_ci_gate_as_the_workflow_does(tmp_path, *args, "--dry-run")
        assert result.returncode == 2, (args, result.stdout, result.stderr)
        assert result.stdout.strip() == ""


# --------------------------------------------------------------------------- the workflow


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


def _run_steps(job: dict) -> str:
    return "\n".join(str(step.get("run", "")) for step in job["steps"])


def test_the_test_job_is_a_matrix_whose_size_is_read_back_not_repeated(workflow) -> None:
    job = workflow["jobs"]["tests"]
    shards = job["strategy"]["matrix"]["shard"]
    assert shards == list(range(1, len(shards) + 1)), "shards must be 1..N with no gap"
    assert job["strategy"]["fail-fast"] is False, "one red slice must not hide the others"

    commands = re.findall(r"ci_gate\.py\s+(.*)", _run_steps(job))
    assert commands == [
        "--only test --shard ${{ matrix.shard }}/${{ strategy.job-total }}"
    ], "the slice count must come from strategy.job-total, not a second hard-coded number"


def test_the_gates_job_runs_every_check_the_slices_do_not(workflow) -> None:
    commands = re.findall(r"ci_gate\.py\s*(.*)", _run_steps(workflow["jobs"]["gates"]))
    assert commands == ["--skip test"]


def test_full_ci_is_red_unless_every_slice_and_the_gates_job_passed(workflow) -> None:
    job = workflow["jobs"]["full-ci"]
    assert sorted(job["needs"]) == ["gates", "tests"]
    # Without always() a failed dependency SKIPS this job, and a skipped job is not a red one.
    assert "always()" in str(job["if"])
    script = _run_steps(job)
    assert re.search(r'test "\$\{\{ needs\.tests\.result \}\}" = "success"', script)
    assert re.search(r'test "\$\{\{ needs\.gates\.result \}\}" = "success"', script)


def test_the_workflow_keeps_the_names_its_readers_look_for(workflow) -> None:
    # core/health/main_ci.py asks `gh run list --workflow "Full CI"`; github_pr_cicd_gate names
    # the check `full-ci`.
    assert workflow["name"] == "Full CI"
    assert "full-ci" in workflow["jobs"]
