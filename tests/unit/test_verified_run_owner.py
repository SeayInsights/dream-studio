"""The owner's commands on a recorded run: approve, promote, marker (work order e35ea1de).

Each test runs a real clone, a real policy, real pytest checks and a real evidence record with a scripted provider, then
acts on what was recorded. No model, network, hook or operator home is involved.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.verified_runs.check_runner import pytest_argv, run_check
from core.verified_runs.duplicates import Registry
from core.verified_runs.evidence import EvidenceStore, EvidenceTampered, read_record
from core.verified_runs.isolation import capture, create_run_workspace
from core.verified_runs.marker import MARKER_SCHEMA, marker_file, read_marker
from core.verified_runs.owner import (
    OwnerActionRefused,
    approve_exception,
    pending_exceptions,
    promote_recorded,
    record_path,
)
from core.verified_runs.providers.base import PROVIDER_ENV, RunOutcome, Usage
from core.verified_runs.session import CheckSpec, TaskSpec, run_verified_task
from core.verified_runs.task_loop import TaskBudget
from interfaces.cli.commands import verified_run as cmd

ADD_BAD = "def add(a, b):\n    return a - b\n"
ADD_GOOD = "def add(a, b):\n    return a + b\n"
TEST_ADD = "from app import add\n\n\ndef test_add_sums():\n    assert add(2, 3) == 5\n    assert add(0, 0) == 0\n"
CONTRACT = json.dumps(
    {
        "contracts": [
            {
                "function": "app.py::add",
                "summary": "returns the arithmetic sum of its two arguments",
                "behaviors": [
                    {
                        "id": "b1",
                        "text": "returns a plus b",
                        "tests": ["test_app.py::test_add_sums"],
                    }
                ],
                "plan": {
                    "checks": [
                        {
                            "check": "test_app.py::test_add_sums",
                            "covers": ["b1"],
                            "oracle": "add(2, 3) == 5",
                        }
                    ]
                },
            }
        ]
    }
)
ADD_CHECK = CheckSpec(
    "add-tests", tuple(pytest_argv("test_app.py")), ("app.py::add",), "the add behavior"
)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.delenv(PROVIDER_ENV, raising=False)


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return done.stdout.strip()


def make_target(tmp_path: Path) -> Path:
    target = tmp_path / "target"
    target.mkdir(parents=True)
    git(target, "init", "-q", "-b", "main")
    (target / "README.md").write_text("x\n", encoding="utf-8")
    git(target, "add", "-A")
    git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    return target


class Scripted:
    name = "scripted"

    def __init__(self, code: str, usage: Usage | None = None):
        self.files = {"app.py": code, "test_app.py": TEST_ADD, "studio-contracts.json": CONTRACT}
        self.usage = usage

    def matrix(self):
        return {}

    def mediation_problem(self, spec):
        return None

    def run(self, spec, policy, on_event=None, stop_check=None):
        for rel, text in self.files.items():
            path = spec.workspace / rel
            if policy.decide("Write", {"file_path": str(path)}).allow:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(text.encode("utf-8"))
        return RunOutcome(
            "completed",
            usage=self.usage or Usage(),
            model="m",
            final_text="done",
            isolation="brokered-api",
        )


def tip(target: Path) -> str:
    return git(target, "rev-parse", "main")


def run(tmp_path: Path, code: str = ADD_GOOD, *, registry: bool = False):
    """A finished run. Without a registry the duplicate gate cannot run: the only gap, and a waivable one."""
    target = make_target(tmp_path)
    home = tmp_path / "home"
    result = run_verified_task(
        target,
        home,
        TaskSpec(
            "write add",
            checks=[ADD_CHECK],
            budget=TaskBudget(max_attempts=1),
        ),
        Scripted(code),
        registry=Registry(tmp_path / "registry.db") if registry else None,
        run_id="r1",
    )
    return target, home, result


# ---- approve -------------------------------------------------------------------------------------------------------


def test_approve_lists_the_waivable_gate_and_issues_one_approval_once(tmp_path):
    _, home, result = run(tmp_path)
    assert result.verdict.outcome == "UNVERIFIED"
    assert [g.name for g in pending_exceptions(home, "r1")] == ["duplicates"]
    first = approve_exception(home, "r1", "duplicates", confirmed=True)
    again = approve_exception(home, "r1", "duplicates", confirmed=True)
    assert first.created is True and again.created is False
    assert again.approval == first.approval
    assert pending_exceptions(home, "r1") == []


def test_approve_without_an_explicit_yes_issues_nothing(tmp_path):
    _, home, _ = run(tmp_path)
    with pytest.raises(OwnerActionRefused, match="explicit yes"):
        approve_exception(home, "r1", "duplicates", confirmed=False)
    assert not (home / "approvals").exists()


def test_approve_refuses_an_unknown_gate_and_names_the_real_ones(tmp_path):
    _, home, _ = run(tmp_path)
    with pytest.raises(OwnerActionRefused) as raised:
        approve_exception(home, "r1", "no_such_gate", confirmed=True)
    assert "duplicates" in str(raised.value) and "checks" in str(raised.value)


def test_approve_refuses_a_gate_that_failed_instead_of_waiving_it(tmp_path):
    _, home, result = run(tmp_path, ADD_BAD)
    assert result.verdict.outcome == "FAIL"
    with pytest.raises(OwnerActionRefused, match="failed"):
        approve_exception(home, "r1", "checks", confirmed=True)


def test_approve_and_promote_refuse_from_inside_a_provider_run(tmp_path, monkeypatch):
    _, home, _ = run(tmp_path)
    monkeypatch.setenv(PROVIDER_ENV, "1")
    with pytest.raises(OwnerActionRefused, match="cannot do it for itself"):
        approve_exception(home, "r1", "duplicates", confirmed=True)
    with pytest.raises(OwnerActionRefused, match="cannot do it for itself"):
        promote_recorded(home, "r1", confirmed=True)


def test_every_process_studio_starts_for_a_run_carries_the_marker_the_owner_commands_refuse_on(
    tmp_path,
):
    target = make_target(tmp_path)
    ws = create_run_workspace(target, tmp_path / "runs", "c1")
    cap = capture(ws)
    probe = f"import os, sys; sys.exit(0 if os.environ.get({PROVIDER_ENV!r}) == '1' else 1)"
    done = run_check(ws.path, (sys.executable, "-c", probe), "env", cap.tree_hash)
    assert done["passed"] is True


# ---- promote -------------------------------------------------------------------------------------------------------


def refusals(home: Path, run_id: str = "r1") -> list[dict]:
    """The owner actions that were refused, kept beside the record and outside its hash chain."""
    log = record_path(home, run_id).with_name("owner-actions.jsonl")
    if not log.is_file():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def test_promote_refuses_an_unverified_run_and_logs_the_refusal_outside_the_chain(tmp_path):
    target, home, result = run(tmp_path)
    before = tip(target)
    head_before = read_record(record_path(home, "r1")).chain.head
    with pytest.raises(OwnerActionRefused, match="UNVERIFIED") as raised:
        promote_recorded(home, "r1", confirmed=True)
    assert "duplicates" in str(raised.value)
    assert tip(target) == before
    record = read_record(record_path(home, "r1"))
    assert record.status == "complete"
    # D5: the refusal did not move the head the owner anchored, so `--anchor` still verifies.
    assert record.chain.head == head_before == result.head
    assert record.payloads("promotion") == []
    assert [(r["action"], r["result"], r["outcome"]) for r in refusals(home)] == [
        ("promote", "refused", "UNVERIFIED")
    ]


def test_an_approved_exception_gives_pass_by_exception_and_the_record_cites_it(tmp_path):
    target, home, result = run(tmp_path)
    before = tip(target)
    approve_exception(home, "r1", "duplicates", confirmed=True)
    done = promote_recorded(home, "r1", confirmed=True)
    assert done.outcome == "PASS_BY_EXCEPTION" and done.waived == ("duplicates",)
    assert tip(target) == done.commit != before
    assert done.tree_hash == result.verdict.tree_hash
    record = read_record(record_path(home, "r1"))
    assert record.status == "complete"
    exception = record.payloads("exception")
    promotion = record.payloads("promotion")
    assert [e["gate"] for e in exception] == ["duplicates"]
    assert exception[0]["tree_hash"] == done.tree_hash
    assert promotion[-1]["result"] == "promoted"
    assert promotion[-1]["cites_exceptions"] == ["duplicates"]
    assert record.chain.head == done.head


def test_a_run_that_passes_without_an_exception_promotes_as_pass(tmp_path):
    target, home, result = run(tmp_path, registry=True)
    assert result.verdict.outcome == "PASS", result.verdict.summary()
    done = promote_recorded(home, "r1", confirmed=True)
    assert done.outcome == "PASS" and done.waived == ()
    assert tip(target) == done.commit


def test_promote_without_an_explicit_yes_changes_nothing(tmp_path):
    target, home, _ = run(tmp_path, registry=True)
    before = tip(target)
    with pytest.raises(OwnerActionRefused, match="explicit yes"):
        promote_recorded(home, "r1", confirmed=False)
    assert tip(target) == before
    assert read_record(record_path(home, "r1")).payloads("promotion") == []


def test_a_recorded_run_is_promoted_once(tmp_path):
    _, home, _ = run(tmp_path, registry=True)
    promote_recorded(home, "r1", confirmed=True)
    with pytest.raises(OwnerActionRefused, match="already promoted"):
        promote_recorded(home, "r1", confirmed=True)


def test_a_passing_run_over_its_token_cap_is_not_promoted_by_the_owner_command_either(tmp_path):
    target = make_target(tmp_path)
    home = tmp_path / "home"
    run_verified_task(
        target,
        home,
        TaskSpec(
            "write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1, max_tokens=100)
        ),
        Scripted(ADD_GOOD, Usage(input_tokens=5000, output_tokens=5000)),
        registry=Registry(tmp_path / "registry.db"),
        run_id="r1",
    )
    before = tip(target)
    with pytest.raises(OwnerActionRefused, match="over its budget"):
        promote_recorded(home, "r1", confirmed=True)
    assert tip(target) == before


def test_a_cap_stop_recorded_after_the_verdict_cannot_be_promoted_even_with_every_exception(
    tmp_path,
):
    """The verdict printed at the end of the run said UNVERIFIED and waivable. A cap stop appended later wins."""
    target, home, _ = run(tmp_path)
    approve_exception(home, "r1", "duplicates", confirmed=True)
    EvidenceStore(record_path(home, "r1")).append(
        "provider", {"name": "scripted", "stop_reason": "retry_limit", "detail": "capped later"}
    )
    before = tip(target)
    with pytest.raises(OwnerActionRefused, match="provider_run"):
        promote_recorded(home, "r1", confirmed=True)
    assert tip(target) == before


def test_a_failed_run_cannot_be_promoted_by_the_owner_command(tmp_path):
    target, home, _ = run(tmp_path, ADD_BAD)
    before = tip(target)
    with pytest.raises(OwnerActionRefused, match="FAIL"):
        promote_recorded(home, "r1", confirmed=True)
    assert tip(target) == before


def test_an_approval_copied_from_another_run_does_not_waive_this_one(tmp_path):
    target, home, _ = run(tmp_path)
    approve_exception(home, "r1", "duplicates", confirmed=True)
    stolen = json.loads((home / "approvals" / "r1.json").read_text(encoding="utf-8"))
    other = tmp_path / "other"
    other.mkdir()
    _, other_home, _ = run(other)
    # the other run is also called r1 in its own home, so re-label it before presenting a copied approval
    for sub in ("runs", "records"):
        (other_home / sub / "r1").rename(other_home / sub / "r2")
    (other_home / "approvals").mkdir()
    (other_home / "approvals" / "r2.json").write_text(json.dumps(stolen), encoding="utf-8")
    assert read_marker(other_home / "runs" / "r2").status == "unreadable"  # marker still says r1
    with pytest.raises(OwnerActionRefused):
        promote_recorded(other_home, "r2", confirmed=True)


def test_an_edited_record_is_refused_by_promote_and_by_approve(tmp_path):
    target, home, _ = run(tmp_path)
    path = record_path(home, "r1")
    path.write_bytes(path.read_bytes().replace(b"write add", b"write sub", 1))
    before = tip(target)
    with pytest.raises(EvidenceTampered):
        promote_recorded(home, "r1", confirmed=True)
    with pytest.raises(EvidenceTampered):
        approve_exception(home, "r1", "duplicates", confirmed=True)
    assert tip(target) == before


def test_a_rewritten_record_is_caught_by_the_anchor_the_run_printed(tmp_path):
    _, home, result = run(tmp_path, registry=True)
    anchor = result.head
    path = record_path(home, "r1")
    lines = path.read_bytes().split(b"\n")
    path.write_bytes(b"\n".join(lines[:-2]) + b"\n")  # cut the tail: still a valid chain
    with pytest.raises(EvidenceTampered):
        promote_recorded(home, "r1", confirmed=True, anchor=anchor)


def test_promote_refuses_when_the_target_moved_and_says_so_in_the_refusal_log(tmp_path):
    target, home, _ = run(tmp_path, registry=True)
    (target / "other.txt").write_text("y\n", encoding="utf-8")
    git(target, "add", "-A")
    git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "moved")
    moved = tip(target)
    with pytest.raises(OwnerActionRefused, match="moved"):
        promote_recorded(home, "r1", confirmed=True)
    assert tip(target) == moved
    assert [r["result"] for r in refusals(home)] == ["refused"]
    assert read_record(record_path(home, "r1")).payloads("promotion") == []


def test_promote_refuses_a_run_whose_workspace_marker_is_gone(tmp_path):
    target, home, _ = run(tmp_path, registry=True)
    marker_file(home / "runs" / "r1").unlink()
    before = tip(target)
    with pytest.raises(OwnerActionRefused, match="unreadable"):
        promote_recorded(home, "r1", confirmed=True)
    assert tip(target) == before


def test_promote_has_no_record_to_act_on_for_an_unknown_run(tmp_path):
    with pytest.raises(OwnerActionRefused, match="no record"):
        promote_recorded(tmp_path, "nope", confirmed=True)


# ---- marker --------------------------------------------------------------------------------------------------------


def test_a_workspace_studio_created_reads_as_managed_and_says_what_it_is_for(tmp_path):
    _, home, _ = run(tmp_path)
    reading = read_marker(home / "runs" / "r1")
    assert reading.status == "managed" and reading.marker["schema"] == MARKER_SCHEMA
    assert reading.marker["run_branch"] == "studio/run/r1"
    assert reading.marker["target_branch"] == "main"


def test_an_ordinary_checkout_is_not_managed(tmp_path):
    assert read_marker(make_target(tmp_path)).status == "not_managed"


@pytest.mark.parametrize(
    "damage",
    ["missing", "garbage", "wrong_schema", "missing_field", "another_run", "not_an_object"],
)
def test_a_marker_that_cannot_be_trusted_is_unreadable_never_not_managed(tmp_path, damage):
    _, home, _ = run(tmp_path)
    workspace = home / "runs" / "r1"
    file = marker_file(workspace)
    body = json.loads(file.read_text(encoding="utf-8"))
    if damage == "missing":
        file.unlink()
    elif damage == "garbage":
        file.write_text("{not json", encoding="utf-8")
    elif damage == "wrong_schema":
        body["schema"] = "something.else"
        file.write_text(json.dumps(body), encoding="utf-8")
    elif damage == "missing_field":
        del body["base_commit"]
        file.write_text(json.dumps(body), encoding="utf-8")
    elif damage == "another_run":
        body["run_id"] = "r9"
        file.write_text(json.dumps(body), encoding="utf-8")
    else:
        file.write_text("[1, 2]", encoding="utf-8")
    assert read_marker(workspace).status == "unreadable"


def test_a_directory_with_only_a_stray_marker_beside_it_is_unreadable_not_managed(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    marker_file(plain).write_text("{}", encoding="utf-8")
    assert read_marker(plain).status == "unreadable"


def test_a_branch_that_disagrees_with_the_marker_is_unreadable(tmp_path):
    _, home, _ = run(tmp_path)
    workspace = home / "runs" / "r1"
    git(workspace, "checkout", "-q", "-b", "studio/run/other")
    assert read_marker(workspace).status == "unreadable"


def test_a_path_that_is_not_a_directory_is_an_error_not_an_answer(tmp_path):
    with pytest.raises(NotADirectoryError):
        read_marker(tmp_path / "missing")


def test_removing_a_workspace_removes_its_marker(tmp_path):
    from core.verified_runs.isolation import remove_workspace

    target = make_target(tmp_path)
    ws = create_run_workspace(target, tmp_path / "runs", "c1")
    assert marker_file(ws.path).exists()
    remove_workspace(ws)
    assert not marker_file(ws.path).exists()


# ---- the commands --------------------------------------------------------------------------------------------------


def parse(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    cmd.register(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(["verified-run", *argv])


def test_the_approve_and_promote_commands_work_end_to_end_with_an_explicit_yes(tmp_path, capsys):
    target, home, _ = run(tmp_path)
    args = parse("approve", "r1", "--runs-home", str(home))
    assert cmd.dispatch(args) == 0
    assert "duplicates" in capsys.readouterr().out
    assert (
        cmd.dispatch(
            parse("approve", "r1", "--gate", "duplicates", "--yes", "--runs-home", str(home))
        )
        == 0
    )
    assert "approved: duplicates" in capsys.readouterr().out
    assert (
        cmd.dispatch(
            parse("approve", "r1", "--gate", "duplicates", "--yes", "--runs-home", str(home))
        )
        == 0
    )
    assert "already approved" in capsys.readouterr().out
    assert cmd.dispatch(parse("promote", "r1", "--yes", "--runs-home", str(home))) == 0
    out = capsys.readouterr().out
    assert "PASS_BY_EXCEPTION" in out and "waived: duplicates" in out
    assert tip(target) in out


def test_the_commands_refuse_without_a_yes_when_there_is_no_terminal(tmp_path, capsys, monkeypatch):
    target, home, _ = run(tmp_path, registry=True)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    before = tip(target)
    assert cmd.dispatch(parse("promote", "r1", "--runs-home", str(home))) == 1
    assert "explicit yes" in capsys.readouterr().err
    assert tip(target) == before


def test_the_marker_command_exits_zero_for_an_answer_and_one_for_an_unreadable_marker(
    tmp_path, capsys
):
    _, home, _ = run(tmp_path)
    workspace = home / "runs" / "r1"
    assert cmd.dispatch(parse("marker", str(workspace), "--json")) == 0
    assert json.loads(capsys.readouterr().out)["data"]["status"] == "managed"
    assert cmd.dispatch(parse("marker", str(tmp_path / "target"))) == 0
    assert capsys.readouterr().out.startswith("not_managed")
    marker_file(workspace).write_text("{broken", encoding="utf-8")
    assert cmd.dispatch(parse("marker", str(workspace))) == 1
    assert capsys.readouterr().out.startswith("unreadable")
    assert cmd.dispatch(parse("marker", str(tmp_path / "missing"))) == 2


def test_the_command_exits_three_for_a_record_that_does_not_verify(tmp_path, capsys):
    _, home, _ = run(tmp_path, registry=True)
    path = record_path(home, "r1")
    path.write_bytes(path.read_bytes().replace(b"write add", b"write sub", 1))
    assert cmd.dispatch(parse("promote", "r1", "--yes", "--runs-home", str(home))) == 3
    assert "does not verify" in capsys.readouterr().err


def test_an_unrunnable_duplicate_check_ends_the_task_unverified_not_in_a_waiver_proof_retry_cap(
    tmp_path,
):
    """Retrying cannot make the duplicate check run, so the task stops at once and the owner can still waive it."""
    target = make_target(tmp_path)
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=3)),
        Scripted(ADD_GOOD),
        registry=None,
        run_id="r1",
    )
    assert result.task.stop == "not_retriable" and len(result.task.attempts) == 1
    assert result.verdict.outcome == "UNVERIFIED"
    stops = [p.get("stop_reason") for p in read_record(result.record_path).payloads("provider")]
    assert "retry_limit" not in stops and "budget_exceeded" not in stops


def test_a_marker_for_a_different_base_than_the_record_is_refused(tmp_path):
    target, home, _ = run(tmp_path, registry=True)
    file = marker_file(home / "runs" / "r1")
    body = json.loads(file.read_text(encoding="utf-8"))
    body["base_commit"] = "0" * 40
    file.write_text(json.dumps(body), encoding="utf-8")
    before = tip(target)
    with pytest.raises(OwnerActionRefused, match="base commit"):
        promote_recorded(home, "r1", confirmed=True)
    assert tip(target) == before


def test_a_checkout_whose_head_cannot_be_read_is_unreadable_not_an_error_or_not_managed(tmp_path):
    _, home, _ = run(tmp_path)
    workspace = home / "runs" / "r1"
    (workspace / ".git" / "HEAD").write_bytes(b"\xff\xfe\x00bad")
    assert read_marker(workspace).status == "unreadable"
