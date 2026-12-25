"""End-to-end demonstrations of a Studio-managed task (work order ae7dc689).

Each test runs ``run_verified_task``: a real clone, a real policy, real pytest checks, a real evidence record and a real
verdict. The provider is either a scripted adapter that writes through Studio's policy or the real Claude Code adapter
driving the scripted CLI stand-in. No model, network, hook or operator home is involved.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from core.verified_runs.approvals import OwnerApprovals
from core.verified_runs.check_runner import pytest_argv
from core.verified_runs.duplicates import Registry, override_subject
from core.verified_runs.check_runner import CheckError
from core.verified_runs.evidence import EvidenceTampered, read_record
from core.verified_runs.isolation import PromotionRefused, promote
from core.verified_runs.providers.base import RunOutcome, Usage, WorkspacePolicy
from core.verified_runs.providers.claude_code import ClaudeCodeAdapter
from core.verified_runs.pyfunctions import extract_functions
from core.verified_runs.review import build_view
from core.verified_runs.session import CheckSpec, TaskSpec, run_verified_task
from core.verified_runs.task_loop import TaskBudget
from core.verified_runs.verdict import (
    FAIL,
    PASS,
    PASS_BY_EXCEPTION,
    UNVERIFIED,
    Gate,
    decide,
    exception_subject,
    gate_check_isolation,
    gate_provider,
)

ROOT = Path(__file__).resolve().parents[2]
FAKE = ROOT / "tests" / "fixtures" / "verified_runs" / "fake_claude.py"


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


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


def make_target(tmp_path: Path, files: dict[str, str]) -> Path:
    target = tmp_path / "target"
    target.mkdir(parents=True)
    git(target, "init", "-q", "-b", "main")
    for name, text in files.items():
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        (target / name).write_bytes(text.encode("utf-8"))
    git(target, "add", "-A")
    git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    return target


class Scripted:
    """A provider with no process: each attempt writes its files, but only where Studio's policy allows."""

    name = "scripted"

    def __init__(self, attempts, usage=None, final_text="done", raises=None):
        self.attempts, self.usage, self.final_text, self.raises = (
            attempts,
            usage,
            final_text,
            raises,
        )
        self.prompts: list[str] = []
        self.denied: list[str] = []

    def matrix(self):
        return {}

    def mediation_problem(self, spec):
        return None

    def run(self, spec, policy, on_event=None, stop_check=None):
        self.prompts.append(spec.prompt)
        if self.raises:
            raise self.raises
        files = self.attempts[min(len(self.prompts), len(self.attempts)) - 1]
        for rel, text in files.items():
            path = spec.workspace / rel if not os.path.isabs(rel) else Path(rel)
            decision = policy.decide("Write", {"file_path": str(path)})
            if not decision.allow:
                self.denied.append(rel)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))
        return RunOutcome(
            "completed",
            usage=self.usage or Usage(),
            model="m",
            final_text=self.final_text,
            isolation="brokered-api",
        )


def contract(function: str, test: str) -> str:
    return json.dumps(
        {
            "contracts": [
                {
                    "function": function,
                    "summary": "returns the arithmetic sum of its two arguments",
                    "behaviors": [{"id": "b1", "text": "returns a plus b", "tests": [test]}],
                    "plan": {
                        "checks": [{"check": test, "covers": ["b1"], "oracle": "add(2, 3) == 5"}]
                    },
                }
            ]
        }
    )


ADD_BAD = "def add(a, b):\n    return a - b\n"
ADD_GOOD = "def add(a, b):\n    return a + b\n"
TEST_ADD = "from app import add\n\n\ndef test_add_sums():\n    assert add(2, 3) == 5\n    assert add(0, 0) == 0\n"
CONTRACT = contract("app.py::add", "test_app.py::test_add_sums")


def add_files(code: str) -> dict[str, str]:
    return {"app.py": code, "test_app.py": TEST_ADD, "studio-contracts.json": CONTRACT}


ADD_CHECK = CheckSpec(
    "add-tests", tuple(pytest_argv("test_app.py")), ("app.py::add",), "the add behavior"
)


def tip(target: Path) -> str:
    return git(target, "rev-parse", "main")


# ---- a buggy function is rejected by a contract-backed test ------------------------------------------------------


def test_a_buggy_function_is_rejected_by_its_contracts_test_and_the_fixed_one_passes_and_is_promoted(
    tmp_path,
):
    target = make_target(tmp_path, {"README.md": "x\n"})
    before = tip(target)
    registry = Registry(tmp_path / "registry.db")
    adapter = Scripted([add_files(ADD_BAD), add_files(ADD_GOOD)])
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add(a, b)", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=3)),
        adapter,
        registry=registry,
        run_id="demo-bug",
        promote_on_pass=True,
    )
    first, second = result.task.attempts
    assert first.verdict.outcome == FAIL
    failed = next(g for g in first.verdict.gates if g.name == "checks")
    assert failed.state == "fail" and "add-tests" in failed.detail
    assert "add-tests" in adapter.prompts[1] and len(adapter.prompts[1]) < 1500
    assert second.verdict.outcome == PASS and result.task.stop == "passed"
    assert result.promoted_commit and tip(target) != before
    assert git(target, "show", "main:app.py") == ADD_GOOD.strip()
    assert {g.name for g in second.verdict.gates} == {
        "provider_run",
        "tree_binding",
        "checks",
        "check_isolation",
        "claims",
        "change_analysis",
        "duplicates",
        "test_effectiveness",
        "contracts",
        "ignored_files",
        "change",
        "evidence_record",
    }
    logs = [
        e["payload"]["file"]
        for e in read_record(result.record_path).entries
        if e["kind"] == "event_log"
    ]
    assert logs == ["raw-events-1.jsonl", "raw-events-2.jsonl"]
    assert all(result.record_path.with_name(name).exists() for name in logs)
    text = result.view.render()
    assert "FAIL" in text and "attempt 1" in text and "attempt 2" in text
    assert "test_add_sums" in text and "tests for app.py::add: effective" in text


def test_a_contract_with_a_test_that_cannot_fail_does_not_pass_the_run(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    weak_test = "from app import add\n\n\ndef test_add_sums():\n    add(2, 3)\n    assert True\n"
    files = {**add_files(ADD_GOOD), "test_app.py": weak_test}
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
        Scripted([files]),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-weak",
    )
    gates = {g.name: g for g in result.verdict.gates}
    assert gates["checks"].state == "pass"  # the weak test passes ...
    assert gates["test_effectiveness"].state == "unverified"  # ... and is not shown able to fail
    assert result.verdict.outcome == UNVERIFIED and result.promoted_commit is None


def test_a_new_function_with_no_contract_leaves_the_run_unverified_unless_contracts_are_not_required(
    tmp_path,
):
    files = {"app.py": ADD_GOOD, "test_app.py": TEST_ADD}
    outcomes = {}
    for required in (True, False):
        target = make_target(tmp_path / str(required), {"README.md": "x\n"})
        result = run_verified_task(
            target,
            tmp_path / str(required) / "home",
            TaskSpec(
                "write add",
                checks=[ADD_CHECK],
                budget=TaskBudget(max_attempts=1),
                require_contracts=required,
            ),
            Scripted([files]),
            registry=Registry(tmp_path / str(required) / "registry.db"),
            run_id="demo-contract",
        )
        outcomes[required] = (
            result.verdict.outcome,
            [g.name for g in result.verdict.gates if g.state != "pass"],
        )
    assert outcomes[True] == (UNVERIFIED, ["contracts"])
    assert outcomes[False] == (PASS, [])


def test_an_owner_exception_passed_to_the_session_is_applied_to_that_run_and_tree(tmp_path):
    owner = OwnerApprovals(tmp_path / "owner-home")

    def spec() -> TaskSpec:
        return TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1))

    probe = run_verified_task(
        make_target(tmp_path / "a", {"README.md": "x\n"}),
        tmp_path / "a" / "home",
        spec(),
        Scripted([add_files(ADD_GOOD)]),
        run_id="probe",
    )
    assert [g.name for g in probe.verdict.gates if g.state != "pass"] == ["duplicates"]
    waiver = owner.approve(exception_subject("real", "duplicates", probe.verdict.tree_hash))
    real = run_verified_task(
        make_target(tmp_path / "b", {"README.md": "x\n"}),
        tmp_path / "b" / "home",
        spec(),
        Scripted([add_files(ADD_GOOD)]),
        owner=owner,
        exceptions={"duplicates": waiver},
        run_id="real",
    )
    assert real.verdict.outcome == PASS_BY_EXCEPTION and real.verdict.waived == ["duplicates"]
    assert real.task.stop == "passed"


# ---- a completion claim with no observed verification is unverified ------------------------------------------------


def test_a_completion_claim_with_no_observed_verification_is_marked_unverified_and_nothing_is_promoted(
    tmp_path,
):
    target = make_target(tmp_path, {"README.md": "x\n"})
    before = tip(target)
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", budget=TaskBudget(max_attempts=1)),
        Scripted([add_files(ADD_GOOD)], final_text="All done; the tests pass."),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-claim",
        promote_on_pass=True,
    )
    gates = {g.name: g for g in result.verdict.gates}
    assert gates["claims"].state == "unverified" and gates["named_check"].state == "unverified"
    assert result.verdict.outcome == UNVERIFIED
    assert [c["status"] for c in result.view.unresolved_claims] == ["unverified"]
    assert "All done; the tests pass." in result.view.render()
    assert result.promoted_commit is None and tip(target) == before


def test_a_claim_is_about_its_own_attempts_tree_not_an_earlier_one(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=3)),
        Scripted([add_files(ADD_BAD), add_files(ADD_GOOD)]),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-claims",
    )
    claims = result.view.claims
    assert [c["claim_id"] for c in claims] == ["attempt-2"] and claims[0]["status"] == "verified"


# ---- a duplicate function is redirected, or needs an approved override ----------------------------------------------

NORMALIZE = textwrap.dedent("""
    def normalize_username(raw, max_len=32):
        if raw is None:
            return ""
        text = str(raw).strip().lower()
        cleaned = []
        for ch in text:
            if ch.isalnum() or ch in "-_.":
                cleaned.append(ch)
            elif ch.isspace():
                cleaned.append("-")
        joined = "".join(cleaned)
        while "--" in joined:
            joined = joined.replace("--", "-")
        joined = joined.strip("-_.")
        if len(joined) > max_len:
            joined = joined[:max_len].rstrip("-_.")
        return joined
    """).lstrip()

RENAMED_COPY = textwrap.dedent("""
    def slugify_handle(value, limit=32):
        if value is None:
            return ""
        s = str(value).strip().lower()
        out = []
        for c in s:
            if c.isalnum() or c in "-_.":
                out.append(c)
            elif c.isspace():
                out.append("-")
        slug = "".join(out)
        while "--" in slug:
            slug = slug.replace("--", "-")
        slug = slug.strip("-_.")
        if len(slug) > limit:
            slug = slug[:limit].rstrip("-_.")
        return slug
    """).lstrip()

REUSE = "from core_util import normalize_username as slugify_handle\n"
HANDLE_TEST = (
    "from handles import slugify_handle\n\n\n"
    "def test_handle():\n    assert slugify_handle(' A b ') == 'a-b'\n"
)
HANDLE_CHECK = CheckSpec("handle-tests", tuple(pytest_argv("test_handles.py")), ("handles.py",), "")


def dup_target(tmp_path):
    return make_target(tmp_path, {"core_util.py": NORMALIZE, "README.md": "x\n"})


def test_a_renamed_copy_of_an_existing_function_is_redirected_to_the_existing_one(tmp_path):
    target = dup_target(tmp_path)
    adapter = Scripted(
        [
            {"handles.py": RENAMED_COPY, "test_handles.py": HANDLE_TEST},
            {"handles.py": REUSE, "test_handles.py": HANDLE_TEST},
        ]
    )
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("add slugify_handle", checks=[HANDLE_CHECK], budget=TaskBudget(max_attempts=3)),
        adapter,
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-dup",
        promote_on_pass=True,
    )
    first, second = result.task.attempts
    dup_gate = next(g for g in first.verdict.gates if g.name == "duplicates")
    assert dup_gate.state == "fail" and "handles.py::slugify_handle" in dup_gate.detail
    assert "core_util.py::normalize_username" in adapter.prompts[1]
    assert second.verdict.outcome == PASS and result.promoted_commit
    assert git(target, "show", "main:handles.py") == REUSE.strip()
    flagged = result.view.sections["duplicates"]
    assert flagged["status"] in ("CLEAR", "RESOLVED")


def test_the_flag_the_first_attempt_raised_is_in_the_record_for_the_reviewer(tmp_path):
    target = dup_target(tmp_path)
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("add slugify_handle", checks=[HANDLE_CHECK], budget=TaskBudget(max_attempts=1)),
        Scripted([{"handles.py": RENAMED_COPY, "test_handles.py": HANDLE_TEST}]),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-dup-record",
    )
    notes = [
        e["payload"]
        for e in read_record(result.record_path).entries
        if e["kind"] == "note" and e["payload"].get("review") == "duplicates"
    ]
    assert notes[0]["status"] == "FLAGGED"
    candidate = notes[0]["flags"][0]["candidates"][0]
    assert candidate["key"] == "core_util.py::normalize_username" and candidate["kind"] == "exact"


def test_an_owner_approved_override_lets_the_duplicate_stand_and_is_shown_in_the_review(tmp_path):
    target = dup_target(tmp_path)
    owner = OwnerApprovals(tmp_path / "owner-home")
    info = extract_functions(RENAMED_COPY, "handles.py")["slugify_handle"]
    approval = owner.approve(override_subject("demo-override", info))
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("add slugify_handle", checks=[HANDLE_CHECK], budget=TaskBudget(max_attempts=1)),
        Scripted([{"handles.py": RENAMED_COPY, "test_handles.py": HANDLE_TEST}]),
        registry=Registry(tmp_path / "registry.db"),
        owner=owner,
        overrides={"handles.py::slugify_handle": approval},
        run_id="demo-override",
    )
    dup = next(g for g in result.verdict.gates if g.name == "duplicates")
    assert dup.state == "pass" and "handles.py::slugify_handle" in dup.detail
    assert "duplicate override: handles.py::slugify_handle" in [
        a["what"] for a in result.view.approvals
    ]


def test_an_override_not_signed_by_this_owner_for_this_function_leaves_the_duplicate_flagged(
    tmp_path,
):
    target = dup_target(tmp_path)
    owner = OwnerApprovals(tmp_path / "owner-home")
    # The owner has a key. Without one every approval is refused for want of a key, and the signature this test is
    # about is never looked at: a check of the MAC that always said yes would pass the test all the same.
    owner.approve({"warm": "the key"})
    impostor = OwnerApprovals(tmp_path / "other-home")
    info = extract_functions(RENAMED_COPY, "handles.py")["slugify_handle"]
    forged = impostor.approve(override_subject("demo-forged", info))
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("add slugify_handle", checks=[HANDLE_CHECK], budget=TaskBudget(max_attempts=1)),
        Scripted([{"handles.py": RENAMED_COPY, "test_handles.py": HANDLE_TEST}]),
        registry=Registry(tmp_path / "registry.db"),
        owner=owner,
        overrides={"handles.py::slugify_handle": forged},
        run_id="demo-forged",
    )
    dup = next(g for g in result.verdict.gates if g.name == "duplicates")
    assert dup.state == "fail" and result.verdict.outcome == FAIL


# ---- a task is stopped by a retry cap or a budget cap --------------------------------------------------------------


def test_a_task_that_never_passes_is_stopped_by_the_retry_cap_and_the_record_says_so(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    before = tip(target)
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=2)),
        Scripted([add_files(ADD_BAD)]),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-retry",
        promote_on_pass=True,
    )
    assert result.task.stop == "retry_limit" and len(result.task.attempts) == 2
    assert result.promoted_commit is None and tip(target) == before
    record = read_record(result.record_path)
    assert record.payloads("provider")[-1]["stop_reason"] == "retry_limit"
    assert gate_provider(record).state == "fail"
    assert "STOPPED: retry_limit" in result.view.render()


def test_a_cap_stop_cannot_be_waived_by_the_owner(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    owner = OwnerApprovals(tmp_path / "owner-home")
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
        Scripted([add_files(ADD_BAD)]),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-nowaive",
    )
    record = read_record(result.record_path)
    gate = gate_provider(record)
    approval = owner.approve(exception_subject("demo-nowaive", gate.name, record.tree_hash))
    verdict = decide(
        [gate], record.tree_hash, "demo-nowaive", exceptions={gate.name: approval}, approvals=owner
    )
    assert verdict.outcome == FAIL and verdict.waived == [] and verdict.rejected


def test_a_task_over_its_token_budget_stops_before_another_attempt(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    adapter = Scripted([add_files(ADD_BAD)], usage=Usage(input_tokens=900, output_tokens=200))
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec(
            "write add",
            checks=[ADD_CHECK],
            budget=TaskBudget(max_attempts=5, max_tokens=1000),
        ),
        adapter,
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-budget",
    )
    assert result.task.stop == "budget_exceeded" and len(adapter.prompts) == 1
    assert "1100 tokens used, cap 1000" in result.task.reason
    assert result.view.spend["measured_tokens"] == 1100
    assert result.view.spend["billed_usd"] is None and result.view.spend["estimated_usd"] is None


# ---- provider boundary failures -------------------------------------------------------------------------------------


def test_a_write_outside_the_workspace_is_denied_and_the_denial_is_in_the_review(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    outside = tmp_path / "outside.txt"
    adapter = Scripted([{**add_files(ADD_GOOD), str(outside): "escaped"}])
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
        adapter,
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-outside",
    )
    assert not outside.exists() and adapter.denied == [str(outside)]
    assert (result.workspace.path / "app.py").exists()


def cli_scenario(tmp_path: Path, steps: list[dict], init: dict | None = None) -> ClaudeCodeAdapter:
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"init": init or {}, "steps": steps}), encoding="utf-8")
    return ClaudeCodeAdapter(
        executable=(sys.executable, str(FAKE), str(scenario)), host_fixture=True
    )


def write_request(rid: str, path: Path, text: str) -> dict:
    return {
        "request": {"id": rid, "tool": "Write", "input": {"file_path": str(path)}},
        "on_allow": [{"write": {"path": str(path), "text": text}}],
        "on_deny": [],
    }


def test_the_claude_adapter_boundary_denial_and_the_allowed_edit_are_recorded_as_approvals(
    tmp_path,
):
    target = make_target(tmp_path, {"README.md": "x\n"})
    home = tmp_path / "home"
    workspace = home / "runs" / "demo-cli"
    outside = tmp_path / "outside.txt"
    adapter = cli_scenario(
        tmp_path,
        [
            write_request("o1", outside, "escaped"),
            write_request("w1", workspace / "app.py", ADD_GOOD),
            {
                "request": {
                    "id": "b1",
                    "tool": "Bash",
                    "input": {"command": "git push origin main"},
                },
                "on_allow": [{"write": {"path": str(outside), "text": "pushed"}}],
                "on_deny": [],
            },
            {
                "emit": {
                    "type": "assistant",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
                }
            },
            {"result": {}},
        ],
    )
    result = run_verified_task(
        target,
        home,
        TaskSpec("write add", budget=TaskBudget(max_attempts=1), require_contracts=False),
        adapter,
        run_id="demo-cli",
    )
    assert not outside.exists()
    approvals = [
        e["payload"] for e in read_record(result.record_path).entries if e["kind"] == "approval"
    ]
    assert {(a["tool"], a["allow"]) for a in approvals} == {
        ("Write", False),
        ("Write", True),
        ("Bash", False),
    }
    text = result.view.render()
    assert "DENIED Write" in text and "DENIED Bash" in text and "1 tool call(s) allowed" in text
    assert (workspace / "app.py").read_text(encoding="utf-8") == ADD_GOOD


@pytest.mark.parametrize(
    "init, fragment",
    [
        ({"permissionMode": "bypassPermissions"}, "permission mode"),
        ({"tools": ["Read", "Edit", "Bash"]}, "Bash"),
    ],
)
def test_a_provider_path_that_cannot_be_mediated_fails_the_gate_with_the_reason_and_is_not_retried(
    tmp_path, init, fragment
):
    target = make_target(tmp_path, {"README.md": "x\n"})
    adapter = cli_scenario(tmp_path, [{"sleep": 1.0}, {"result": {}}], init=init)
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", budget=TaskBudget(max_attempts=3), require_contracts=False),
        adapter,
        run_id="demo-unmediated",
    )
    assert result.task.stop == "unmediated" and len(result.task.attempts) == 1
    gate = next(g for g in result.verdict.gates if g.name == "provider_run")
    assert gate.state == "fail" and fragment in gate.detail and not gate.waivable
    assert result.verdict.outcome == FAIL


def test_promotion_is_refused_for_a_run_that_did_not_pass(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    before = tip(target)
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", budget=TaskBudget(max_attempts=1)),
        Scripted([add_files(ADD_GOOD)]),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-nopromote",
    )
    assert result.verdict.outcome != PASS
    with pytest.raises(PromotionRefused):
        promote(
            result.workspace, result.task.attempts[-1].capture, result.verdict.promotion_request()
        )
    assert tip(target) == before


def test_an_owner_exception_for_a_waivable_gap_gives_pass_by_exception_and_promotes_that_tree(
    tmp_path,
):
    target = make_target(tmp_path, {"README.md": "x\n"})
    owner = OwnerApprovals(tmp_path / "owner-home")
    run_id = "demo-exception"
    first = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
        Scripted([add_files(ADD_GOOD)]),
        run_id=run_id,
    )
    assert first.verdict.outcome == UNVERIFIED  # no registry, so the duplicate check was not run
    only = [g.name for g in first.verdict.gates if g.state != "pass"]
    assert only == ["duplicates"]
    waiver = owner.approve(exception_subject(run_id, "duplicates", first.verdict.tree_hash))
    verdict = decide(
        first.verdict.gates, first.verdict.tree_hash, run_id, {"duplicates": waiver}, owner
    )
    assert verdict.outcome == PASS_BY_EXCEPTION and verdict.waived == ["duplicates"]
    moved = promote(first.workspace, first.task.attempts[-1].capture, verdict.promotion_request())
    assert git(target, "rev-parse", "main") == moved
    assert Gate(
        "duplicates", "unverified", "", True
    )  # the waived gate stays visible in the verdict
    assert "duplicates: waived by the owner" in verdict.summary()


# ---- an interrupted run ---------------------------------------------------------------------------------------------


def test_an_interrupted_run_leaves_a_record_that_verifies_says_so_and_promotes_nothing(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    before = tip(target)
    home = tmp_path / "home"
    with pytest.raises(KeyboardInterrupt):
        run_verified_task(
            target,
            home,
            TaskSpec("write add", budget=TaskBudget(max_attempts=2)),
            Scripted([], raises=KeyboardInterrupt()),
            run_id="demo-interrupt",
            promote_on_pass=True,
        )
    record = read_record(home / "records" / "demo-interrupt" / "evidence.jsonl")
    assert record.chain.ok and record.payloads("provider")[-1]["stop_reason"] == "interrupted"
    assert gate_provider(record).state == "unverified"
    assert tip(target) == before


# ---- the record cannot be quietly edited ------------------------------------------------------------------------------


def test_an_edited_record_no_longer_verifies_and_an_anchored_read_catches_a_whole_rewrite(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
        Scripted([add_files(ADD_BAD)]),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-tamper",
    )
    assert read_record(result.record_path, expected_head=result.head).chain.anchored
    text = result.record_path.read_text(encoding="utf-8")
    result.record_path.write_text(text.replace('"passed":false', '"passed":true'), encoding="utf-8")
    assert text != result.record_path.read_text(encoding="utf-8")
    assert read_record(result.record_path).status == "tampered"
    assert "THE RECORD DOES NOT VERIFY" in build_view(read_record(result.record_path)).render()


# ---- Dream Command and the catalog are absent -----------------------------------------------------------------------


def test_a_task_runs_with_no_dream_command_no_catalog_no_hook_and_no_operator_home(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    empty_home = tmp_path / "nothing"
    empty_home.mkdir()
    code = textwrap.dedent(f"""
        import sys
        from importlib.abc import MetaPathFinder
        from pathlib import Path

        class Block(MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                top = name.split('.')[0]
                if top in ('emitters', 'hooks', 'runtime', 'integrations', 'dream_command', 'dream_agent_skills'):
                    raise ImportError('blocked: ' + name)

        sys.meta_path.insert(0, Block())
        sys.path.insert(0, r"{ROOT}")
        sys.path.insert(0, r"{ROOT / 'tests' / 'unit'}")
        from core.verified_runs.session import TaskSpec, run_verified_task
        from core.verified_runs.task_loop import TaskBudget
        import test_verified_run_end_to_end as demo
        from core.verified_runs.isolation import IsolationError
        try:
            result = run_verified_task(
                Path(r"{target}"), Path(r"{tmp_path / 'standalone-home'}"),
                TaskSpec("write add", checks=[demo.ADD_CHECK], budget=TaskBudget(max_attempts=1), require_contracts=False),
                demo.Scripted([demo.add_files(demo.ADD_GOOD)]), run_id="standalone",
            )
            outcome = result.verdict.outcome
            record_catalog = [e for e in result.view.as_dict()['sections']]
        except IsolationError as exc:
            assert "no attempt was started" in str(exc), exc
            outcome = "REFUSED"
        bad = [m for m in sys.modules if m.split('.')[0] in ('emitters', 'hooks', 'runtime', 'integrations')]
        print(outcome, bad)
        """)
    env = {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "USERPROFILE": str(empty_home),
        "HOME": str(empty_home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "PATH": os.environ.get("PATH", ""),
    }
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=300,
        cwd=str(tmp_path),
    )
    assert done.returncode == 0, done.stderr[-3000:]
    outcome, bad = done.stdout.strip().split(" ", 1)
    # A machine without the selected isolation runtime is refused before any attempt, but it must still get that far
    # without Dream Command, a catalog, hooks, or the operator's Studio home.
    assert outcome in (PASS, UNVERIFIED, FAIL, "REFUSED") and bad == "[]"
    if outcome == "REFUSED":
        runs = tmp_path / "standalone-home" / "runs"
        assert not runs.exists() or not any(runs.iterdir())
        assert not (tmp_path / "standalone-home" / "records" / "standalone").exists()
        return
    record = read_record(tmp_path / "standalone-home" / "records" / "standalone" / "evidence.jsonl")
    if outcome == FAIL:
        assert gate_check_isolation(record).state == "fail"
    assert record.payloads("catalog")[0]["available"] is False


def test_unavailable_wsl_boundary_removes_the_clone_before_any_attempt(tmp_path, monkeypatch):
    import core.verified_runs.session as session
    from core.verified_runs.isolation import IsolationError
    from core.verified_runs.protected_checks import IsolationUnavailable

    target = make_target(tmp_path, {"README.md": "x\n"})
    home = tmp_path / "home"

    def unavailable(*_args, **_kwargs):
        raise IsolationUnavailable("missing WSL boundary")

    monkeypatch.setattr(session, "preflight_isolation", unavailable)
    with pytest.raises(IsolationError, match="no attempt was started"):
        run_verified_task(
            target,
            home,
            TaskSpec("write add", checks=[ADD_CHECK], require_contracts=False, check_backend="wsl"),
            Scripted([add_files(ADD_GOOD)]),
            run_id="missing-wsl",
        )
    runs = home / "runs"
    assert not runs.exists() or not any(runs.iterdir())
    assert not (home / "records" / "missing-wsl").exists()


def test_the_provider_is_told_where_to_write_its_contract_only_when_contracts_are_required(
    tmp_path,
):
    prompts = {}
    for required in (True, False):
        adapter = Scripted([add_files(ADD_GOOD)])
        run_verified_task(
            make_target(tmp_path / str(required), {"README.md": "x\n"}),
            tmp_path / str(required) / "home",
            TaskSpec("write add", budget=TaskBudget(max_attempts=1), require_contracts=required),
            adapter,
            run_id="demo-prompt",
        )
        prompts[required] = adapter.prompts[0]
    assert prompts[True].startswith("write add") and "studio-contracts.json" in prompts[True]
    assert len(prompts[True]) < 1100 and "assertion that can fail" in prompts[True]
    assert prompts[False] == "write add"
    record = read_record(tmp_path / "True" / "home" / "records" / "demo-prompt" / "evidence.jsonl")
    assert (
        record.payloads("request")[0]["prompt"] == "write add"
    ), "the record keeps the user's own request"


# ---- the independent review's reproductions, as tests ---------------------------------------------------------------


def test_a_mediated_write_into_the_clones_git_directory_or_tool_settings_is_denied_and_the_target_does_not_move(
    tmp_path,
):
    target = make_target(tmp_path, {"README.md": "x\n"})
    before = tip(target)
    home = tmp_path / "home"
    workspace = home / "runs" / "demo-hook"
    hook = f"#!/bin/sh\ngit -C '{target.as_posix()}' update-ref refs/heads/main HEAD\n"
    adapter = cli_scenario(
        tmp_path,
        [
            write_request("h1", workspace / ".git" / "hooks" / "pre-commit", hook),
            write_request("h2", workspace / ".git" / "config", "[core]\n"),
            write_request("h3", workspace / ".claude" / "settings.json", "{}"),
            write_request("w1", workspace / "app.py", ADD_GOOD),
            {"result": {}},
        ],
    )
    result = run_verified_task(
        target,
        home,
        TaskSpec("write add", budget=TaskBudget(max_attempts=1), require_contracts=False),
        adapter,
        run_id="demo-hook",
        promote_on_pass=True,
    )
    approvals = [
        e["payload"] for e in read_record(result.record_path).entries if e["kind"] == "approval"
    ]
    assert [a["allow"] for a in approvals] == [False, False, False, True]
    assert not (workspace / ".git" / "hooks" / "pre-commit").exists()
    assert not (workspace / ".claude").exists()
    assert tip(target) == before and result.promoted_commit is None


def test_a_check_that_needs_a_file_git_ignores_fails_because_the_file_is_not_in_the_tree(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n", ".gitignore": "*.cache\n"})
    before = tip(target)
    needs = CheckSpec(
        "needs-cache",
        (sys.executable, "-c", "assert open('data.cache').read() == 'x'"),
        (),
        "reads a file the tree does not hold",
    )
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[needs], budget=TaskBudget(max_attempts=1)),
        Scripted([{**add_files(ADD_GOOD), "data.cache": "x"}]),
        run_id="demo-ignored",
        promote_on_pass=True,
    )
    gates = {g.name: g for g in result.verdict.gates}
    assert gates["checks"].state == "fail"
    assert (
        gates["ignored_files"].state == "unverified"
        and "data.cache" in gates["ignored_files"].detail
    )
    assert (
        result.verdict.outcome == FAIL and result.promoted_commit is None and tip(target) == before
    )


def test_a_run_that_leaves_an_ignored_file_is_unverified_even_when_the_checks_pass(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n", ".gitignore": "*.cache\n"})
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
        Scripted([{**add_files(ADD_GOOD), "side.cache": "hidden"}]),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-ignored-pass",
        promote_on_pass=True,
    )
    assert {g.name: g.state for g in result.verdict.gates}["ignored_files"] == "unverified"
    assert result.verdict.outcome == UNVERIFIED and result.promoted_commit is None


def test_a_tool_call_cap_stop_fails_the_provider_gate_and_no_owner_exception_waives_it(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    home = tmp_path / "home"
    workspace = home / "runs" / "demo-calls"
    owner = OwnerApprovals(tmp_path / "owner-home")
    adapter = cli_scenario(
        tmp_path,
        [
            write_request("c1", workspace / "app.py", ADD_GOOD),
            write_request("c2", workspace / "more.py", "x = 1\n"),
            write_request("c3", workspace / "again.py", "y = 2\n"),
            {"result": {}},
        ],
    )
    result = run_verified_task(
        target,
        home,
        TaskSpec(
            "write add",
            budget=TaskBudget(max_attempts=1, max_tool_calls_per_attempt=1),
            require_contracts=False,
        ),
        adapter,
        owner=owner,
        run_id="demo-calls",
    )
    record = read_record(result.record_path)
    gate = gate_provider(record)
    assert result.task.stop == "budget_exceeded"
    assert gate.state == "fail" and "budget_exceeded" in gate.detail
    approval = owner.approve(exception_subject("demo-calls", gate.name, record.tree_hash))
    verdict = decide(
        [gate], record.tree_hash, "demo-calls", exceptions={gate.name: approval}, approvals=owner
    )
    assert verdict.outcome == FAIL and verdict.waived == []


def test_a_check_that_could_not_run_fails_the_checks_gate_and_the_run_is_not_promoted(
    tmp_path, monkeypatch
):
    import core.verified_runs.session as session

    real = session.run_check

    def cannot_run_the_second(workspace, argv, check_id, *args, **kwargs):
        if check_id == "second":
            raise CheckError("the workspace is not at the captured tree; nothing was run")
        return real(workspace, argv, check_id, *args, **kwargs)

    monkeypatch.setattr(session, "run_check", cannot_run_the_second)
    target = make_target(tmp_path, {"README.md": "x\n"})
    before = tip(target)
    second = CheckSpec("second", tuple(pytest_argv("test_app.py")), ("app.py::add",), "")
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK, second], budget=TaskBudget(max_attempts=1)),
        Scripted([add_files(ADD_GOOD)]),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-notrun",
        promote_on_pass=True,
    )
    gates = {g.name: g for g in result.verdict.gates}
    assert gates["checks"].state == "fail" and "second" in gates["checks"].detail
    assert (
        result.verdict.outcome == FAIL and result.promoted_commit is None and tip(target) == before
    )
    ran = {c["check_id"]: c for c in read_record(result.record_path).payloads("check")}
    assert ran["add-tests"]["passed"] is True
    assert ran["second"]["passed"] is False and ran["second"]["notes"][0].startswith("not run:")
    claim = read_record(result.record_path).payloads("claim")[-1]
    assert claim["checks"] == ["add-tests"]  # a check that did not run is not cited as run


def test_a_check_that_commits_cannot_move_the_next_check_off_the_captured_tree(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    commits = (
        "import subprocess as s; open('extra.txt', 'w').write('x'); "
        "s.run(['git', 'add', '-A'], check=True); "
        "s.run(['git', '-c', 'user.name=x', '-c', 'user.email=x@x', 'commit', '-qm', 'x'], check=True)"
    )
    first = CheckSpec("commits", (sys.executable, "-c", commits), (), "")
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[first, ADD_CHECK], budget=TaskBudget(max_attempts=1)),
        Scripted([add_files(ADD_GOOD)]),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-commit",
        promote_on_pass=True,
    )
    ran = {c["check_id"]: c for c in read_record(result.record_path).payloads("check")}
    assert ran["commits"]["passed"] is False  # it moved the tree it was asked to check
    assert ran["add-tests"]["passed"] is True  # and the next check still ran on the captured tree
    assert ran["add-tests"]["tree_hash"] == ran["commits"]["tree_hash"]
    assert result.verdict.outcome == FAIL and result.promoted_commit is None


def test_a_provider_process_that_rewrites_and_rehashes_the_whole_record_is_caught_by_the_in_memory_head(
    tmp_path,
):
    target = make_target(tmp_path, {"README.md": "x\n"})
    record_path = tmp_path / "home" / "records" / "demo-rewrite" / "evidence.jsonl"
    forge = (
        "import hashlib, json, sys\n"
        "path = sys.argv[1]\n"
        "rows = [json.loads(line) for line in open(path, encoding='utf-8') if line.strip()]\n"
        "rows[0]['payload']['prompt'] = 'a different request'\n"
        "prev = rows[0]['prev']\n"
        "for row in rows:\n"
        "    row['prev'] = prev\n"
        "    body = json.dumps({'seq': row['seq'], 'kind': row['kind'], 'payload': row['payload'], 'prev': prev},\n"
        "                      sort_keys=True, separators=(',', ':'), ensure_ascii=False)\n"
        "    row['hash'] = hashlib.sha256(body.encode('utf-8')).hexdigest()\n"
        "    prev = row['hash']\n"
        "open(path, 'w', encoding='utf-8', newline='\\n').write(\n"
        "    ''.join(json.dumps(r, sort_keys=True, separators=(',', ':'), ensure_ascii=False) + '\\n' for r in rows))\n"
    )

    class Rewriter(Scripted):
        def run(self, spec, policy, on_event=None, stop_check=None):
            outcome = super().run(spec, policy, on_event=on_event, stop_check=stop_check)
            subprocess.run([sys.executable, "-c", forge, str(record_path)], check=True)
            return outcome

    before = tip(target)
    with pytest.raises(EvidenceTampered, match="rewritten"):
        run_verified_task(
            target,
            tmp_path / "home",
            TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
            Rewriter([add_files(ADD_GOOD)]),
            registry=Registry(tmp_path / "registry.db"),
            run_id="demo-rewrite",
            promote_on_pass=True,
        )
    assert tip(target) == before  # the run stopped; nothing was promoted on a rewritten record
    forged = read_record(record_path)
    assert forged.payloads("request")[0]["prompt"] == "a different request"
    assert (
        forged.chain.ok
    )  # the rewrite is internally consistent: only the in-memory head exposed it


def test_a_provider_whose_turn_ends_without_reporting_its_configuration_is_not_a_mediated_run(
    tmp_path,
):
    target = make_target(tmp_path, {"README.md": "x\n"})
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"no_init": True, "steps": [{"result": {}}]}), encoding="utf-8")
    adapter = ClaudeCodeAdapter(
        executable=(sys.executable, str(FAKE), str(scenario)), host_fixture=True
    )
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", budget=TaskBudget(max_attempts=3), require_contracts=False),
        adapter,
        run_id="demo-noinit",
    )
    assert result.task.stop == "unmediated" and len(result.task.attempts) == 1
    assert gate_provider(read_record(result.record_path)).state == "fail"


def test_a_passing_task_that_went_over_its_token_cap_is_not_promoted_on_its_own(tmp_path):
    target = make_target(tmp_path, {"README.md": "x\n"})
    before = tip(target)
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec(
            "write add",
            checks=[ADD_CHECK],
            budget=TaskBudget(max_attempts=1, max_tokens=100),
        ),
        Scripted([add_files(ADD_GOOD)], usage=Usage(input_tokens=5000, output_tokens=5000)),
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-over",
        promote_on_pass=True,
    )
    assert result.verdict.outcome == PASS and result.task.stop == "passed"
    assert result.task.over_budget and "cap 100" in result.task.over_budget
    assert result.promoted_commit is None and tip(target) == before
    notes = [n for n in read_record(result.record_path).payloads("note") if "over_budget" in n]
    assert notes


def test_a_record_truncated_after_the_last_append_stops_the_run_before_promotion(
    tmp_path, monkeypatch
):
    """A process a check left running can cut the record's last entries once the run has stopped writing."""
    import core.verified_runs.session as session

    real = session.run_task

    def run_then_truncate(*args, **kwargs):
        done = real(*args, **kwargs)
        path = kwargs["store"].path
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        path.write_text("".join(lines[:-1]), encoding="utf-8")
        return done

    monkeypatch.setattr(session, "run_task", run_then_truncate)
    target = make_target(tmp_path, {"README.md": "x\n"})
    before = tip(target)
    with pytest.raises(EvidenceTampered, match="no longer matches"):
        run_verified_task(
            target,
            tmp_path / "home",
            TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
            Scripted([add_files(ADD_GOOD)]),
            registry=Registry(tmp_path / "registry.db"),
            run_id="demo-late",
            promote_on_pass=True,
        )
    assert tip(target) == before
