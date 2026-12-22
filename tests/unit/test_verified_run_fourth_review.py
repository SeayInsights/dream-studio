"""Regression tests for the defects the fourth independent review reproduced (work orders ee9f8328, 77a27fa9, cf5bd412,
e35ea1de).

Each test states the defect it closes. They are kept apart from the module tests so the review's findings can be read
as a set. D-numbers are the review's own.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.verified_runs import mutation as mutation_module
from core.verified_runs import task_loop as task_loop_module
from core.verified_runs.check_runner import pytest_argv
from core.verified_runs.duplicates import Registry
from core.verified_runs.evidence import read_record
from core.verified_runs.isolation import (
    PromotionRefused,
    PromotionRequest,
    capture,
    create_run_workspace,
    promote,
)
from core.verified_runs.marker import marker_file, read_marker
from core.verified_runs.owner import (
    OwnerActionRefused,
    approve_exception,
    load_exceptions,
    pending_exceptions,
    promote_recorded,
    record_path,
    why_nothing_to_waive,
)
from core.verified_runs.providers.base import (
    PROVIDER_ENV,
    RunOutcome,
    Usage,
    WorkspacePolicy,
)
from core.verified_runs.session import CheckSpec, TaskSpec, run_verified_task
from core.verified_runs.task_loop import AGENT_FIXABLE, TaskBudget
from core.verified_runs.verdict import Gate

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


def make_target(tmp_path: Path, files: dict[str, str] | None = None) -> Path:
    target = tmp_path / "target"
    target.mkdir(parents=True)
    git(target, "init", "-q", "-b", "main")
    for name, text in (files or {"README.md": "x\n"}).items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(target, "add", "-A")
    git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    return target


def tip(target: Path) -> str:
    return git(target, "rev-parse", "main")


class Scripted:
    name = "scripted"

    def __init__(self, code: str = ADD_GOOD, usage: Usage | None = None, on_run=None):
        self.files = {"app.py": code, "test_app.py": TEST_ADD, "studio-contracts.json": CONTRACT}
        self.usage, self.on_run = usage, on_run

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
        if self.on_run:
            self.on_run()
        return RunOutcome("completed", usage=self.usage or Usage(), model="m", final_text="done")


def run(
    tmp_path: Path,
    code: str = ADD_GOOD,
    *,
    checks=(ADD_CHECK,),
    registry: bool = False,
    budget: TaskBudget | None = None,
    usage: Usage | None = None,
    promote_on_pass: bool = False,
    on_run=None,
):
    target = make_target(tmp_path)
    home = tmp_path / "home"
    result = run_verified_task(
        target,
        home,
        TaskSpec("write add", checks=list(checks), budget=budget or TaskBudget(max_attempts=1)),
        Scripted(code, usage, on_run),
        registry=Registry(tmp_path / "registry.db") if registry else None,
        run_id="r1",
        promote_on_pass=promote_on_pass,
    )
    return target, home, result


def refusals(home: Path, run_id: str = "r1") -> list[dict]:
    log = record_path(home, run_id).with_name("owner-actions.jsonl")
    if not log.is_file():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


# ---- D1: promotion must not shadow a file the holder checkout has but git does not list ---------------------------------


def _promotable(tmp_path: Path, files: dict[str, str] | None = None):
    target = make_target(tmp_path, files)
    return target, create_run_workspace(target, tmp_path / "runs", "r1")


def _exclude(target: Path, *names: str) -> None:
    (target / ".git" / "info" / "exclude").write_text("\n".join(names) + "\n", encoding="utf-8")


def test_a_rename_onto_a_locally_excluded_file_is_refused(tmp_path):
    """D1: with rename detection a rename onto the excluded file was not listed as an addition, so it was replaced."""
    target, ws = _promotable(tmp_path, {"README.md": "x\n", "old.txt": "payload that is moved\n"})
    _exclude(target, "kept.txt")
    (target / "kept.txt").write_text("MINE\n", encoding="utf-8")
    git(ws.path, "mv", "old.txt", "kept.txt")
    cap = capture(ws)
    before = tip(target)
    with pytest.raises(PromotionRefused, match="overwrite"):
        promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert tip(target) == before
    assert (target / "kept.txt").read_text(encoding="utf-8") == "MINE\n"


def test_an_addition_with_a_non_ascii_name_cannot_shadow_a_local_file(tmp_path):
    """D1: the names were read in git's quoted form (an octal escape), which matched no path on disk."""
    target, ws = _promotable(tmp_path)
    name = "caf\u00e9.txt"
    _exclude(target, name)
    (target / name).write_text("MINE\n", encoding="utf-8")
    (ws.path / name).write_text("PROVIDER\n", encoding="utf-8")
    cap = capture(ws)
    before = tip(target)
    with pytest.raises(PromotionRefused, match="overwrite"):
        promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert tip(target) == before
    assert (target / name).read_text(encoding="utf-8") == "MINE\n"


def test_an_addition_under_a_path_the_holder_has_as_a_file_is_refused(tmp_path):
    """D1: a run adds ``docs/readme.md`` where the holder checkout has an untracked FILE named ``docs``."""
    target, ws = _promotable(tmp_path)
    _exclude(target, "docs")
    (target / "docs").write_text("MINE\n", encoding="utf-8")
    (ws.path / "docs").mkdir()
    (ws.path / "docs" / "readme.md").write_text("PROVIDER\n", encoding="utf-8")
    cap = capture(ws)
    before = tip(target)
    with pytest.raises(PromotionRefused, match="overwrite"):
        promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert tip(target) == before
    assert (target / "docs").read_text(encoding="utf-8") == "MINE\n"


def test_an_addition_at_a_dangling_link_in_the_holder_is_refused(tmp_path):
    """exists() is false for a link whose destination is missing, but writing the path would still replace the link."""
    target, ws = _promotable(tmp_path)
    _exclude(target, "alias")
    try:
        os.symlink(target / "nowhere", target / "alias")
    except (OSError, NotImplementedError):
        pytest.skip("this machine cannot create a symbolic link")
    (ws.path / "alias").write_text("PROVIDER\n", encoding="utf-8")
    cap = capture(ws)
    before = tip(target)
    with pytest.raises(PromotionRefused, match="overwrite"):
        promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert tip(target) == before


def test_an_ordinary_addition_still_promotes(tmp_path):
    """The guard above must not refuse a clean addition (a test that only refuses proves nothing)."""
    target, ws = _promotable(tmp_path)
    (ws.path / "new.txt").write_text("fine\n", encoding="utf-8")
    cap = capture(ws)
    commit = promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert tip(target) == commit
    assert (target / "new.txt").read_text(encoding="utf-8") == "fine\n"


# ---- D2: the policy against glob spellings and device names ----------------------------------------------------------


def make_policy(windows: bool | None = None) -> WorkspacePolicy:
    ws = Path(tempfile.mkdtemp())
    (ws / ".git").mkdir()
    return WorkspacePolicy(
        ws,
        ("Read", "Glob", "Grep", "Edit", "Write", "MultiEdit"),
        protected_names=(".git", ".claude"),
        windows=windows,
    )


@pytest.mark.parametrize(
    "pattern",
    [
        ".g\\it/logs/**",
        "{.git/logs/HEAD,x}",
        "{.git/logs,x}/**",
        "{/etc,x}/*",
        "{~,x}/*",
        "{$HOME,x}/*",
        "@(.git)/**",
        "+(.git)/**",
        ".g[[:alpha:]]t/*",
        "*.*",
        "src/*.*",
        "**/*t*",
    ],
)
def test_a_glob_built_from_braces_escapes_or_classes_that_could_name_run_control_state_is_denied(
    pattern,
):
    """D2: a backslash read only as a separator, braces were expanded per segment, and extglob/class forms passed."""
    policy = make_policy()
    assert not policy.decide("Glob", {"pattern": pattern}).allow
    assert not policy.decide("Grep", {"pattern": "x", "glob": pattern}).allow


@pytest.mark.parametrize(
    "pattern",
    ["**/*.py", "**/*.{py,md}", "src/**/*.py", ".github/**", "*", "tests/test_*.py", "docs/*.md"],
)
def test_ordinary_globs_are_still_allowed(pattern):
    """The deliberate over-blocking is narrow: a folder name or an extension keeps a search usable."""
    policy = make_policy()
    assert policy.decide("Glob", {"pattern": pattern}).allow
    assert policy.decide("Grep", {"pattern": "x", "glob": pattern}).allow


def test_a_denied_glob_says_what_to_ask_for_instead():
    decision = make_policy().decide("Glob", {"pattern": "*.*"})
    assert not decision.allow and "src/**/*.py" in decision.reason


@pytest.mark.parametrize(
    "name", ["CON", "con", "NUL", "aux.txt", "COM1", "lpt9.log", "CONIN$", "CONOUT$", "PRN.md"]
)
def test_a_windows_device_name_is_denied_as_a_path_part(name):
    """A device name opens a device on Windows whatever the folder; it is never a file of the run.

    Windows is passed, not read from the machine: off Windows these are ordinary names (fifth review, C11).
    """
    policy = make_policy(windows=True)
    assert not policy.decide("Write", {"file_path": f"sub/{name}"}).allow
    assert not policy.decide("Read", {"file_path": name}).allow


# ---- D3: the mutation harness runs provider-written tests, so it carries the marker ------------------------------------


def test_the_mutation_harness_runs_its_tests_with_the_provider_marker(tmp_path, monkeypatch):
    seen: dict[str, str] = {}

    def fake_run_bounded(argv, root, env, timeout_s):
        seen.update(env)
        return SimpleNamespace(timed_out=False, exit_code=0)

    monkeypatch.setattr(mutation_module, "run_bounded", fake_run_bounded)
    mutation_module._run_tests(tmp_path, ["test_x.py::test_y"], 5.0)
    assert seen.get(PROVIDER_ENV) == "1"


# ---- D4: a cap the run went over is known whichever way the run ended -----------------------------------------------


BIG = Usage(input_tokens=900, output_tokens=900)


def test_a_run_that_ended_unverified_while_over_budget_is_flagged_and_cannot_be_waived_into_a_promotion(
    tmp_path,
):
    """D4: the over-budget note was written only for a pass, so an owner waiving the gap promoted an over-cap run."""
    target, home, result = run(
        tmp_path, budget=TaskBudget(max_attempts=1, max_tokens=100), usage=BIG
    )
    assert result.task.stop == "not_retriable" and result.task.over_budget
    notes = [n for n in read_record(result.record_path).payloads("note") if "over_budget" in n]
    assert notes
    assert pending_exceptions(home, "r1") == []
    assert any("over budget" in why for why in why_nothing_to_waive(home, "r1"))
    with pytest.raises(OwnerActionRefused, match="would not let"):
        approve_exception(home, "r1", "duplicates", confirmed=True)
    before = tip(target)
    with pytest.raises(OwnerActionRefused):
        promote_recorded(home, "r1", confirmed=True)
    assert tip(target) == before


def test_a_run_that_ended_while_its_wall_time_cap_passed_is_flagged(tmp_path, monkeypatch):
    """The wall-time branch of the over-budget flag had no test: removing it left every test green."""
    clock = [0.0]
    monkeypatch.setattr(
        task_loop_module, "time", SimpleNamespace(monotonic=lambda: clock[0]), raising=True
    )

    def pass_time():
        clock[0] += 100.0

    _, _, result = run(
        tmp_path, budget=TaskBudget(max_attempts=1, max_wall_s=50.0), on_run=pass_time
    )
    assert result.task.over_budget and "wall time" in result.task.over_budget


# ---- D5: a refused owner action must not move the head the owner anchored ---------------------------------------------


def test_a_refused_promotion_leaves_the_anchor_valid_and_is_logged_beside_the_record(tmp_path):
    _, home, result = run(tmp_path)
    with pytest.raises(OwnerActionRefused):
        promote_recorded(home, "r1", confirmed=True)
    # the anchor taken at the end of the run still matches: nothing was appended to the chain
    assert [g.name for g in pending_exceptions(home, "r1", anchor=result.head)] == ["duplicates"]
    assert [r["action"] for r in refusals(home)] == ["promote"]


# ---- D6: no named check ---------------------------------------------------------------------------------------------


def test_a_task_with_no_named_check_stops_at_once_and_is_not_retried(tmp_path):
    _, _, result = run(tmp_path, checks=(), registry=True, budget=TaskBudget(max_attempts=3))
    assert result.task.stop == "not_retriable" and len(result.task.attempts) == 1
    states = {g.name: g.state for g in result.verdict.gates}
    assert states["named_check"] == "unverified"


def test_an_unverified_claim_that_only_follows_from_no_named_check_does_not_cost_attempts():
    """D6: with nothing named, no verification result exists for a claim to link to; the agent cannot supply one.

    A missing contract or weak test is another matter, and the fifth review (C10) showed it must still be retried.
    """

    def gate(name: str, state: str) -> Gate:
        return Gate(name, state, "detail", True)

    gates = [gate("named_check", "unverified"), gate("claims", "unverified")]
    assert not task_loop_module._retriable(_Stub(gates))
    # a real failure the agent can fix still earns an attempt, named check or not
    assert task_loop_module._retriable(_Stub([*gates, gate("change_analysis", "fail")]))
    # and without the missing-check gate, an unverified contracts gap is retried as before
    assert task_loop_module._retriable(_Stub([gate("contracts", "unverified")]))


class _Stub:
    """What ``_retriable`` reads of a verdict: its gates and which of them were waived."""

    def __init__(self, gates):
        self.gates, self.waived = gates, {}


def test_the_owner_can_waive_the_named_check_hold_and_the_record_says_which_gate(tmp_path):
    target, home, result = run(tmp_path, checks=(), registry=True)
    # nothing was verified, so both the missing check and the claim with nothing to link to are the owner's to waive
    assert {g.name for g in pending_exceptions(home, "r1")} == {"named_check", "claims"}
    approve_exception(home, "r1", "named_check", confirmed=True)
    with pytest.raises(OwnerActionRefused, match="UNVERIFIED"):
        promote_recorded(home, "r1", confirmed=True)  # one waived gap is not enough
    approve_exception(home, "r1", "claims", confirmed=True)
    done = promote_recorded(home, "r1", confirmed=True)
    assert done.outcome == "PASS_BY_EXCEPTION" and set(done.waived) == {"named_check", "claims"}
    assert tip(target) == done.commit
    exceptions = read_record(result.record_path).payloads("exception")
    assert {e["gate"] for e in exceptions} == {"named_check", "claims"}


def test_approve_refuses_a_gate_whose_waiver_would_not_let_the_run_pass(tmp_path):
    """D6: an approval for a run that has a failed gate is an approval that does nothing; it is not issued."""
    _, home, result = run(tmp_path, ADD_BAD)
    assert result.verdict.outcome == "FAIL"
    assert pending_exceptions(home, "r1") == []
    with pytest.raises(OwnerActionRefused):
        approve_exception(home, "r1", "duplicates", confirmed=True)
    assert not (home / "approvals").exists()


def test_the_removal_of_ignored_files_from_the_agent_fixable_set_is_caught():
    """P8: an ignored file the agent left behind is something the agent can remove on another attempt."""
    assert "ignored_files" in AGENT_FIXABLE


# ---- D7: the approvals file ---------------------------------------------------------------------------------------------


def test_an_approvals_file_of_the_wrong_shape_is_refused_not_half_read(tmp_path):
    _, home, _ = run(tmp_path)
    file = home / "approvals" / "r1.json"
    file.parent.mkdir(parents=True)
    for body in (
        "[]",
        '{"gate_exception": []}',
        '{"gate_exception": {"duplicates": {"mac": 1}}}',
        "{",
    ):
        file.write_text(body, encoding="utf-8")
        with pytest.raises(OwnerActionRefused):
            load_exceptions(home, "r1")
        with pytest.raises(OwnerActionRefused):
            approve_exception(home, "r1", "duplicates", confirmed=True)


def test_an_approval_that_no_longer_verifies_is_issued_again(tmp_path):
    _, home, _ = run(tmp_path)
    first = approve_exception(home, "r1", "duplicates", confirmed=True)
    file = home / "approvals" / "r1.json"
    body = json.loads(file.read_text(encoding="utf-8"))
    body["gate_exception"]["duplicates"]["mac"] = "0" * len(first.approval.mac)
    file.write_text(json.dumps(body), encoding="utf-8")
    again = approve_exception(home, "r1", "duplicates", confirmed=True)
    assert again.created is True and again.approval.mac == first.approval.mac


def test_two_approves_at_once_keep_both_approvals_and_the_same_gate_is_created_once(tmp_path):
    _, home, _ = run(tmp_path, checks=(), registry=False)
    # unverified on three waivable gates: duplicates (no registry), named_check, and the claim with nothing to link to
    gates = ("duplicates", "named_check", "claims")
    assert {g.name for g in pending_exceptions(home, "r1")} == set(gates)
    answers: list = []
    errors: list = []

    def approve(gate: str) -> None:
        try:
            answers.append(approve_exception(home, "r1", gate, confirmed=True))
        except Exception as exc:  # recorded for the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=approve, args=(g,)) for g in (*gates, *gates)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert set(load_exceptions(home, "r1")) == set(gates)
    assert sorted(a.gate for a in answers if a.created) == sorted(gates)


# ---- D8: the marker is read for the checkout the folder is in ---------------------------------------------------------


def test_the_marker_is_read_for_dot_and_for_a_folder_inside_the_run(tmp_path, monkeypatch):
    _, home, _ = run(tmp_path)
    workspace = home / "runs" / "r1"
    (workspace / "sub" / "deeper").mkdir(parents=True)
    expected = read_marker(workspace)
    assert expected.status == "managed"
    monkeypatch.chdir(workspace)
    assert read_marker(Path(".")).status == "managed"
    assert read_marker(workspace / "sub" / "deeper").marker == expected.marker


# ---- D9: a run promoted by its own session is known to be promoted ------------------------------------------------------


def test_a_run_the_session_promoted_is_seen_as_promoted_by_the_owner_command(tmp_path):
    target, home, result = run(tmp_path, registry=True, promote_on_pass=True)
    assert result.verdict.outcome == "PASS" and result.promoted_commit == tip(target)
    record = read_record(record_path(home, "r1"))
    assert [p["result"] for p in record.payloads("promotion")] == ["promoted"]
    with pytest.raises(OwnerActionRefused, match="already promoted"):
        promote_recorded(home, "r1", confirmed=True)
    assert tip(target) == result.promoted_commit


@pytest.mark.parametrize("field", ["target_repo", "target_branch", "base_commit"])
def test_a_marker_that_names_another_repository_branch_or_base_is_refused(tmp_path, field):
    target, home, _ = run(tmp_path, registry=True)
    file = marker_file(home / "runs" / "r1")
    body = json.loads(file.read_text(encoding="utf-8"))
    body[field] = "elsewhere" if field != "base_commit" else "0" * 40
    file.write_text(json.dumps(body), encoding="utf-8")
    before = tip(target)
    with pytest.raises(OwnerActionRefused):
        promote_recorded(home, "r1", confirmed=True)
    assert tip(target) == before


# ---- the policy's path resolution (survivors P21, P22) -------------------------------------------------------------------


def _link(link: Path, destination: Path) -> bool:
    try:
        os.symlink(destination, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(destination)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return done.returncode == 0
    return False


def test_a_link_inside_the_workspace_that_leads_to_git_is_protected_and_one_that_leads_out_is_not_inside(
    tmp_path,
):
    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    policy = WorkspacePolicy(ws, ("Read", "Write"), protected_names=(".git",))
    to_git, to_out = ws / "alias", ws / "leaves"
    if not (_link(to_git, ws / ".git") and _link(to_out, outside)):
        pytest.skip("this machine cannot create a directory link")
    # resolve() is what sees through the link; without it both answers are wrong
    assert policy._protected(str(to_git / "config")) is True
    assert policy._inside(str(to_out / "x.txt")) is False
    assert policy._inside(str(ws / "plain.txt")) is True
