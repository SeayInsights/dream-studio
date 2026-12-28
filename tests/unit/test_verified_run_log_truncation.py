"""A cut check output keeps its head and its tail, says what is missing, and points at the whole log kept in the record
(work order c5385f7e, task ebd87b55).

Before, a check's output was cut to its last 4000 characters and nothing said so: the first error, an import that failed
at the top, was gone, and so was the rest. These run real child processes (a Python one-liner) so the cut is the cut the
harness makes.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from core.verified_runs import wsl_checks
from core.verified_runs.check_runner import pytest_argv
from core.verified_runs.evidence import (
    EvidenceStore,
    LogArtifacts,
    read_record,
    verify_log_artifacts,
)
from core.verified_runs.proc import FULL_LOG_CHARS, OutputWindow, keep_full_logs, run_bounded
from core.verified_runs.providers.base import RunOutcome, Usage
from core.verified_runs.session import CheckSpec, TaskSpec, run_verified_task
from core.verified_runs.task_loop import TaskBudget
from core.verified_runs.verdict import gate_evidence


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


_LONG = "print('FIRST-LINE'); print('m' * 20000); print('LAST-LINE')"


def _run(code=_LONG, max_output=4000, tmp_path=None):
    return run_bounded([sys.executable, "-c", code], tmp_path, dict(os.environ), 60, max_output)


# ---- the window ----------------------------------------------------------------------------------------------------


def test_an_output_that_fits_is_returned_exactly():
    window = OutputWindow(100)
    window.feed("abc\n")
    window.feed("def\n")
    assert window.text() == "abc\ndef\n" and window.chars == 8


def test_an_output_at_exactly_the_bound_is_not_cut():
    window = OutputWindow(10)
    window.feed("0123456789")
    assert window.text() == "0123456789"


def test_a_cut_output_keeps_head_and_tail_inside_the_bound_and_counts_what_is_missing():
    window = OutputWindow(1000)
    body = "".join(f"line {n:05d}\n" for n in range(5000))  # 55,000 characters
    for start in range(0, len(body), 4096):  # fed in chunks, as a stream is
        window.feed(body[start : start + 4096])
    text = window.text()
    assert text.startswith("line 00000\n") and text.endswith("line 04999\n")
    assert len(text) <= 1000 and window.chars == len(body)
    marker = text[text.index("[...") : text.index("...]") + 4]
    omitted = int(marker.split()[1])
    head, _, tail = text.partition("\n[...")
    tail = tail.partition("...]\n")[2]
    assert len(head) + omitted + len(tail) == len(body)
    assert "full log not kept" in marker


def test_the_bound_of_zero_keeps_nothing():
    window = OutputWindow(0)
    window.feed("abc")
    assert window.text() == "" and window.chars == 3


# ---- a real process ------------------------------------------------------------------------------------------------


def test_a_process_whose_output_is_cut_still_shows_its_first_and_last_line(tmp_path):
    ran = _run(tmp_path=tmp_path)
    assert ran.exit_code == 0 and ran.output_chars > 20000
    assert "FIRST-LINE" in ran.output_tail and "LAST-LINE" in ran.output_tail
    assert "characters omitted; full log not kept" in ran.output_tail
    assert len(ran.output_tail) <= 4000


def test_a_short_output_is_untouched(tmp_path):
    ran = _run("print('hello')", tmp_path=tmp_path)
    assert ran.output_tail.strip() == "hello" and "omitted" not in ran.output_tail


def test_with_a_sink_the_marker_names_the_file_and_the_sink_gets_the_whole_output(tmp_path):
    seen = []

    def sink(text, label):
        seen.append((text, label))
        return "log-001-x.txt"

    with keep_full_logs(sink):
        ran = _run(tmp_path=tmp_path)
    assert "full log kept as log-001-x.txt" in ran.output_tail
    ((whole, label),) = seen
    assert whole.startswith("FIRST-LINE") and whole.rstrip().endswith("LAST-LINE")
    assert len(whole) == ran.output_chars and label.startswith("python")


def test_a_sink_is_not_asked_for_an_output_that_was_not_cut(tmp_path):
    with keep_full_logs(lambda *a: pytest.fail("asked for a log that was not cut")):
        _run("print('short')", tmp_path=tmp_path)


def test_a_sink_that_cannot_store_the_log_leaves_a_marker_that_says_so(tmp_path):
    def failing(text, label):
        raise OSError("disk full")

    with keep_full_logs(failing):
        ran = _run(tmp_path=tmp_path)
    assert "full log not kept" in ran.output_tail and "LAST-LINE" in ran.output_tail


def test_a_log_longer_than_the_keep_limit_is_kept_up_to_it_and_says_so(monkeypatch):
    monkeypatch.setattr("core.verified_runs.proc.FULL_LOG_CHARS", 3000)
    seen = []
    with keep_full_logs(lambda text, label: seen.append(text) or "log-001-x.txt"):
        window = OutputWindow(500)
        window.feed("z" * 9000)
        window.text()
    assert len(seen[0]) < 3300 and "the rest is not kept" in seen[0]
    assert FULL_LOG_CHARS == 2_000_000


def test_the_wsl_runner_cuts_the_same_way(tmp_path, monkeypatch):
    """Its reader thread only feeds the window; the sink is read in the calling thread that made it."""
    monkeypatch.chdir(tmp_path)
    kept = []

    def sink(text, label):
        kept.append(text)
        return "log-001-wsl.txt"

    with keep_full_logs(sink):
        ran = wsl_checks._run_wsl_bounded([sys.executable, "-c", _LONG], 60, 4000)
    assert "FIRST-LINE" in ran.output_tail and "LAST-LINE" in ran.output_tail
    assert "full log kept as log-001-wsl.txt" in ran.output_tail and len(ran.output_tail) <= 4000
    assert kept and kept[0].startswith("FIRST-LINE") and ran.output_chars == len(kept[0])


# ---- the record vouches for the file ----------------------------------------------------------------------------------


def _record_with_one_log(tmp_path):
    store = EvidenceStore(tmp_path / "rec" / "evidence.jsonl")
    sink = LogArtifacts(store)
    name = sink("the whole log\n" * 500, "pytest")
    return store, sink, name


def test_a_kept_log_is_a_file_beside_the_record_and_a_hashed_entry_in_it(tmp_path):
    store, _, name = _record_with_one_log(tmp_path)
    assert name == "log-001-pytest.txt" and (store.path.parent / name).is_file()
    record = read_record(store.path)
    (entry,) = [n["truncated_output"] for n in record.payloads("note")]
    assert entry["file"] == name and entry["chars"] == len("the whole log\n" * 500)
    assert verify_log_artifacts(record) is None


def test_a_log_that_was_changed_or_removed_after_it_was_recorded_is_found(tmp_path):
    store, _, name = _record_with_one_log(tmp_path)
    target = store.path.parent / name
    target.write_text("edited", encoding="utf-8")
    record = read_record(store.path)
    assert "is not the one the record hashed" in verify_log_artifacts(record)
    assert gate_evidence(record).state == "fail"
    target.unlink()
    record = read_record(store.path)
    assert "is missing" in verify_log_artifacts(record)
    assert gate_evidence(record).state == "fail" and "is missing" in gate_evidence(record).detail


def test_no_more_than_the_limit_of_logs_are_kept_per_run(tmp_path):
    store = EvidenceStore(tmp_path / "rec" / "evidence.jsonl")
    sink = LogArtifacts(store)
    names = [sink("x", "c") for _ in range(LogArtifacts.MAX_FILES + 2)]
    assert names[: LogArtifacts.MAX_FILES] == [f"log-{n:03d}-c.txt" for n in range(1, 41)]
    assert names[-2:] == [None, None]
    assert len(list(store.path.parent.glob("log-*.txt"))) == LogArtifacts.MAX_FILES


# ---- through a verified run ----------------------------------------------------------------------------------------


_NOISY_TEST = (
    "from app import add\n\n\ndef test_add():\n"
    "    print('FIRST-LINE')\n    print('m' * 12000)\n    assert add(2, 3) == 5, 'LAST-LINE'\n"
)


class _Writes:
    name = "scripted"

    def matrix(self):
        return {}

    def mediation_problem(self, spec):
        return None

    def run(self, spec, policy, on_event=None, stop_check=None):
        (spec.workspace / "app.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8"
        )
        (spec.workspace / "test_app.py").write_text(_NOISY_TEST, encoding="utf-8")
        return RunOutcome(
            "completed", usage=Usage(), model="m", final_text="done", isolation="brokered-api"
        )


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_a_failing_check_with_a_long_output_leaves_a_recorded_full_log_the_cut_text_points_to(
    tmp_path,
):
    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q", "-b", "main")
    (target / "README.md").write_text("x\n", encoding="utf-8")
    _git(target, "add", "-A")
    _git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    spec = TaskSpec(
        "make add add",
        require_contracts=False,
        checks=[CheckSpec("add", tuple(pytest_argv("test_app.py")))],
        budget=TaskBudget(max_attempts=1),
    )
    result = run_verified_task(target, tmp_path / "home", spec, _Writes(), run_id="r1")
    record = read_record(result.record_path)
    (check,) = record.payloads("check")
    tail = check["output_tail"]
    assert "characters omitted; full log kept as log-" in tail and check["output_chars"] > 12000
    assert "LAST-LINE" in tail  # the assertion message closes pytest's summary: the tail kept it
    logs = [n["truncated_output"] for n in record.payloads("note") if "truncated_output" in n]
    assert logs and logs[0]["file"] in tail
    kept = (result.record_path.parent / logs[0]["file"]).read_bytes().decode("utf-8")
    assert "FIRST-LINE" in kept and "m" * 12000 in kept and len(kept) == check["output_chars"]
    assert verify_log_artifacts(record) is None
