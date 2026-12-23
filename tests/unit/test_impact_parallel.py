"""The impact set can run as several pytest processes at once, and runs every file exactly once.

The risk in splitting a selection is the one every split has: a test file that lands in no
process is a test that never runs, and the step still goes green. So the partition is pinned as
a partition (every file once, none twice, none invented), and a real multi-process run is made
to prove that each file's tests execute once, that the processes do not share a home, and that
a failure in any one of them fails the step.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import yaml

from interfaces.cli import impact_tests_gate as gate

REPO_ROOT = Path(__file__).resolve().parents[2]


# -- the partition ---------------------------------------------------------------------------


def _files(tmp_path: Path, sizes: list[int]) -> list[str]:
    names = []
    for index, size in enumerate(sizes):
        name = f"test_f{index:02d}.py"
        (tmp_path / name).write_text("#" * size, encoding="utf-8")
        names.append(name)
    return names


@pytest.mark.parametrize("count", [1, 2, 3, 4, 7, 50])
def test_every_file_lands_in_exactly_one_group(tmp_path, count):
    tests = _files(tmp_path, [10, 400, 30, 5, 900, 60, 7, 7, 120, 3, 3000])
    groups = gate.partition(tests, count, tmp_path)

    flat = [t for group in groups for t in group]
    assert sorted(flat) == sorted(tests), "a file was dropped or run twice"
    assert len(flat) == len(set(flat))
    assert 1 <= len(groups) <= min(count, len(tests))
    assert all(groups), "an empty group would be a process with nothing to run"


def test_a_group_keeps_the_selection_order(tmp_path):
    tests = _files(tmp_path, [50, 40, 30, 20, 10, 60, 70, 80])
    shuffled = [tests[i] for i in (5, 2, 7, 0, 3, 6, 1, 4)]
    for group in gate.partition(shuffled, 3, tmp_path):
        assert group == [t for t in shuffled if t in group]


def test_more_processes_than_files_never_makes_an_empty_one(tmp_path):
    tests = _files(tmp_path, [1, 2])
    groups = gate.partition(tests, 8, tmp_path)
    assert len(groups) == 2
    assert sorted(t for g in groups for t in g) == sorted(tests)


def test_one_process_is_the_selection_unchanged(tmp_path):
    tests = _files(tmp_path, [9, 1, 5])
    assert gate.partition(tests, 1, tmp_path) == [tests]


def test_a_file_that_cannot_be_measured_still_gets_a_group(tmp_path):
    """A path that vanished between selection and weighing is weighed as 1, not dropped."""
    tests = _files(tmp_path, [100, 200]) + ["test_gone.py"]
    flat = [t for group in gate.partition(tests, 2, tmp_path) for t in group]
    assert sorted(flat) == sorted(tests)


def test_the_real_selection_is_partitioned_without_loss():
    """The sweep tests are the real, large part of every selection."""
    tests = gate.sweep_tests(REPO_ROOT) + list(gate.ALWAYS_RUN)
    tests = sorted(set(tests))
    assert len(tests) > 20
    groups = gate.partition(tests, 4, REPO_ROOT)
    assert sorted(t for g in groups for t in g) == tests
    assert len(groups) == 4


def test_the_partition_is_the_same_every_time(tmp_path):
    tests = _files(tmp_path, [10, 400, 30, 5, 900, 60])
    assert gate.partition(tests, 3, tmp_path) == gate.partition(list(tests), 3, tmp_path)


# -- a real run, in separate processes -------------------------------------------------------

_RECORDER = """
import os
import pathlib

def test_{name}():
    out = pathlib.Path(os.environ["IMPACT_PARALLEL_OUT"])
    out.mkdir(exist_ok=True)
    (out / "{name}").write_text(
        os.environ.get("HOME", "") + "|" + str(os.getpid()), encoding="utf-8"
    )
    assert {passes}
"""


def _make_env(out: Path):
    def make() -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
        env["IMPACT_PARALLEL_OUT"] = str(out)
        # The child pytest processes share this fixture's rootdir. Their cache
        # plugin writes temporary files there and can race during collection.
        env["PYTEST_ADDOPTS"] = "-p no:cacheprovider"
        # a home of its own, as ci_gate._isolated_test_env makes one per call
        home = out.parent / f"home-{len(list(out.parent.glob('home-*')))}"
        home.mkdir()
        env["HOME"] = env["USERPROFILE"] = str(home)
        return env

    return make


def _write_tests(tmp_path: Path, names: list[str], failing: tuple[str, ...] = ()) -> list[str]:
    # its own config makes tmp_path the rootdir, as the sibling test for run_pytest does
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    paths = []
    for name in names:
        path = tmp_path / f"test_{name}.py"
        path.write_text(
            _RECORDER.format(name=name, passes="1 == 2" if name in failing else "1 == 1"),
            encoding="utf-8",
        )
        paths.append(str(path))
    return paths


def test_each_file_runs_once_in_its_own_process_with_its_own_home(tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    names = ["a", "b", "c", "d", "e", "f"]
    tests = _write_tests(tmp_path, names)

    code = gate.run_pytest_parallel(tests, 3, _make_env(out))

    assert code == 0
    ran = {p.name: p.read_text(encoding="utf-8") for p in out.iterdir()}
    assert sorted(ran) == sorted(names), "a selected file did not run"
    homes = {value.split("|")[0] for value in ran.values()}
    pids = {value.split("|")[1] for value in ran.values()}
    assert len(pids) == 3, f"expected three processes, saw {len(pids)}"
    assert (
        len(homes) == 3
    ), "processes shared a home: the environment was built once, not per process"
    log = capsys.readouterr().out
    assert "[1/3]" in log and "[3/3]" in log
    assert log.count("exit code 0") == 3


def test_parallel_pump_preserves_unencodable_failure_output(tmp_path, monkeypatch):
    import io

    tests = _write_tests(tmp_path, ["a", "b"])
    (tmp_path / "test_a.py").write_text(
        "import os\n\ndef test_a():\n"
        "    print(chr(0xfffd), flush=True)\n"
        "    print(os.environ['IMPACT_OUTPUT_SENTINEL'], flush=True)\n"
        "    assert False\n",
        encoding="utf-8",
    )
    base_env = _make_env(tmp_path / "out")

    def make_env():
        env = base_env()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTEST_ADDOPTS"] = "-s -p no:cacheprovider"
        env["IMPACT_OUTPUT_SENTINEL"] = "after-unencodable-child-output"
        return env

    sink = io.BytesIO()
    console = io.TextIOWrapper(sink, encoding="cp1252", errors="strict", write_through=True)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", console)
        code = gate.run_pytest_parallel(tests, 2, make_env)
    console.flush()
    output = sink.getvalue().decode("cp1252")
    assert code != 0
    assert any(
        line.startswith(("[1/2] \\ufffd", "[2/2] \\ufffd")) for line in output.splitlines()
    ), "the pump did not preserve the escaped child output line"
    assert any(
        line.startswith(("[1/2] ", "[2/2] ")) and line.endswith("after-unencodable-child-output")
        for line in output.splitlines()
    ), "the pump stopped before the next child output line"
    assert "[impact-tests] process 1/2" in output
    assert "[impact-tests] process 2/2" in output


@pytest.mark.parametrize("failing", ["a", "b", "c", "d", "e", "f"])
def test_a_failure_in_any_one_process_fails_the_step(tmp_path, failing):
    """Whichever process the red file lands in, first or last, the step is red."""
    out = tmp_path / "out"
    names = ["a", "b", "c", "d", "e", "f"]
    tests = _write_tests(tmp_path, names, failing=(failing,))
    assert gate.run_pytest_parallel(tests, 3, _make_env(out)) != 0
    # the other processes still finished: one red file does not hide the rest of the run
    assert {p.name for p in out.iterdir()} == set(names)


def test_one_process_is_the_sequential_path(tmp_path):
    out = tmp_path / "out"
    tests = _write_tests(tmp_path, ["a", "b"])
    assert gate.run_pytest_parallel(tests, 1, _make_env(out)) == 0
    pids = {p.read_text(encoding="utf-8").split("|")[1] for p in out.iterdir()}
    assert len(pids) == 1


def test_the_selection_files_are_removed(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    before = set(tmp_path.glob("impact-tests-*.args"))
    out = tmp_path / "out"
    gate.run_pytest_parallel(_write_tests(tmp_path, ["a", "b", "c"]), 3, _make_env(out))
    assert set(tmp_path.glob("impact-tests-*.args")) == before


# -- the flag, and the workflow -----------------------------------------------------------------


def test_jobs_accepts_a_count_or_auto_and_refuses_the_rest():
    import argparse

    assert gate._jobs("4") == 4
    assert 1 <= gate._jobs("auto") <= 4
    for bad in ("0", "-2", "many", ""):
        with pytest.raises(argparse.ArgumentTypeError):
            gate._jobs(bad)


def test_the_default_is_one_process_so_a_bare_run_is_unchanged():
    assert gate._parse_args([]).jobs == 1
    assert gate._parse_args(["--jobs", "3"]).jobs == 3


def test_pr_smoke_runs_the_impact_set_in_parallel_and_keeps_its_check_names():
    """The three required status checks are named after the job and its matrix. A shard matrix
    on this job would rename them and leave branch protection waiting for names that no longer
    appear, so the parallelism is inside the step, and the job keeps its name."""
    ci = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    job = ci["jobs"]["pr-smoke"]
    assert job["name"] == "pr-smoke (${{ matrix.os }})"
    assert job["strategy"]["matrix"] == {"os": ["ubuntu-latest", "macos-latest", "windows-latest"]}
    runs = [str(s.get("run", "")) for s in job["steps"]]
    step = next(r for r in runs if "interfaces/cli/impact_tests_gate.py" in r)
    assert "--jobs" in step.split(), step


def test_the_gate_runs_as_a_script_with_jobs_without_importing_through_pytest():
    """CI starts it as ``python interfaces/cli/impact_tests_gate.py``: the repository root is
    not on sys.path unless the script puts it there."""
    import subprocess

    done = subprocess.run(
        [
            sys.executable,
            "-S",
            str(REPO_ROOT / "interfaces/cli/impact_tests_gate.py"),
            "--jobs",
            "x",
        ],
        cwd=str(REPO_ROOT.parent),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={k: v for k, v in os.environ.items() if k not in ("PYTHONPATH",)},
        check=False,
    )
    assert done.returncode == 2, done.stderr
    assert "--jobs takes a number or 'auto'" in done.stderr
