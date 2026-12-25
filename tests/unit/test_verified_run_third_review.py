"""Regression tests for the defects the third independent review reproduced (work order 0db2a9e5 and its neighbours).

Each test states the defect it closes. They are kept apart from the module tests so the review's findings can be read
as a set.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.verified_runs import session as session_module
from core.verified_runs.check_runner import pytest_argv
from core.verified_runs.duplicates import Registry
from core.verified_runs.evidence import RecordRewrittenAfterPromotion, read_record
from core.verified_runs.isolation import (
    PromotionRefused,
    PromotionRequest,
    capture,
    create_run_workspace,
    promote,
)
from core.verified_runs.owner import OwnerActionRefused, promote_recorded
from core.verified_runs.providers.base import (
    PROVIDER_ENV,
    RunOutcome,
    Usage,
    WorkspacePolicy,
)
from core.verified_runs.providers.claude_code import ClaudeCodeAdapter
from core.verified_runs.session import CheckSpec, TaskSpec, run_verified_task
from core.verified_runs.task_loop import TaskBudget
from interfaces.cli.commands import verified_run as cmd

ADD_BAD = "def add(a, b):\n    return a - b\n"
ADD_GOOD = "def add(a, b):\n    return a + b\n"
TEST_ADD = "from app import add\n\n\ndef test_add_sums():\n    assert add(2, 3) == 5\n    assert add(0, 0) == 0\n"


def contract(properties: list[dict] | None = None) -> str:
    body = {
        "function": "app.py::add",
        "summary": "returns the arithmetic sum of its two arguments",
        "behaviors": [
            {"id": "b1", "text": "returns a plus b", "tests": ["test_app.py::test_add_sums"]}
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
    if properties:
        body["properties"] = properties
    return json.dumps({"contracts": [body]})


def covered_contract() -> str:
    """The contract with its property covered by the plan, so the only thing open is what the test is about."""
    body = json.loads(contract([COMMUTES]))
    body["contracts"][0]["plan"]["checks"][0]["covers"] = ["b1", "p1"]
    return json.dumps(body)


COMMUTES = {
    "id": "p1",
    "text": "addition commutes",
    "params": {"a": "integers()", "b": "integers()"},
    "expect": "b + a",
}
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
        (target / name).write_text(text, encoding="utf-8")
    git(target, "add", "-A")
    git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    return target


def tip(target: Path) -> str:
    return git(target, "rev-parse", "main")


class Scripted:
    """Each attempt writes its own files and reports its own usage (None: the provider reported none)."""

    name = "scripted"

    def __init__(self, attempts: list[tuple[str, Usage | None]], contracts: str, final_text="done"):
        self.attempts, self.contracts, self.final_text = attempts, contracts, final_text
        self.calls = 0

    def matrix(self):
        return {}

    def mediation_problem(self, spec):
        return None

    def run(self, spec, policy, on_event=None, stop_check=None):
        code, usage = self.attempts[min(self.calls, len(self.attempts) - 1)]
        self.calls += 1
        files = {"app.py": code, "test_app.py": TEST_ADD, "studio-contracts.json": self.contracts}
        for rel, text in files.items():
            path = spec.workspace / rel
            if policy.decide("Write", {"file_path": str(path)}).allow:
                path.write_bytes(text.encode("utf-8"))
        return RunOutcome(
            "completed",
            usage=usage or Usage(),
            model="m",
            final_text=self.final_text,
            isolation="brokered-api",
        )


# ---- D1, D2: the policy ----------------------------------------------------------------------------------------------


def make_policy() -> WorkspacePolicy:
    ws = Path(tempfile.mkdtemp())
    (ws / ".git").mkdir()
    return WorkspacePolicy(
        ws,
        ("Read", "Glob", "Grep", "Edit", "Write", "MultiEdit"),
        protected_names=(".git", ".claude"),
    )


@pytest.mark.parametrize(
    "path",
    [
        ".claude./settings.json",
        ".claude../settings.json",
        ".claude.../x",
        ".claude /x",
        ".CLAUDE./settings.local.json",
        pytest.param(
            ".claude.\\settings.json",
            marks=pytest.mark.skipif(
                os.name != "nt", reason="a backslash separates folders only on Windows"
            ),
        ),
        ".GIT/config",
        ".git./config",
    ],
)
def test_a_protected_folder_is_denied_under_every_spelling_windows_treats_as_the_same_name(path):
    """D1: ``.claude.`` names ``.claude`` on NTFS, and the folder does not exist yet, so resolve() did not fold it."""
    decision = make_policy().decide("Write", {"file_path": path})
    assert not decision.allow and "run-control state" in decision.reason


@pytest.mark.parametrize(
    "pattern",
    [
        "*git/**",
        "?git/config",
        "[.]git/config",
        "{.git,x}/config",
        "{.g,x}it/config",
        ".{g}it/config",
        "[!a]git/config",
        "*it/config",
        "?claude/*",
        "{.claude}/*",
        "!.git/x",
        "{a,b}{c,d}{e,f}{g,h}{i,j}{k,l}{m,n}/x",
    ],
)
def test_a_glob_that_could_match_a_protected_folder_is_denied_whatever_its_syntax(pattern):
    """D2: braces, classes, ``?`` and a leading ``*`` can all spell ``.git``; only a literal and dot forms were checked."""
    policy = make_policy()
    assert not policy.decide("Glob", {"pattern": pattern}).allow
    assert not policy.decide("Grep", {"pattern": "x", "glob": pattern}).allow


@pytest.mark.parametrize(
    "pattern", ["**/*.py", "src/**/*.md", "*.json", ".github/**", "tests/*/test_*.py", "{a,b}/*.py"]
)
def test_an_ordinary_glob_is_still_allowed(pattern):
    assert make_policy().decide("Glob", {"pattern": pattern}).allow


# ---- D3: caps over a partial total -----------------------------------------------------------------------------------


def test_a_token_cap_is_not_met_by_a_total_over_only_the_attempts_that_reported(tmp_path):
    """D3: attempt 2 reported nothing, so 'under 100 tokens' is unknown; the task stops instead of passing."""
    target = make_target(tmp_path)
    scripted = Scripted(
        [
            (ADD_BAD, Usage(input_tokens=15, output_tokens=15)),
            (ADD_BAD, None),
            (ADD_GOOD, Usage(output_tokens=20)),
        ],
        contract(),
    )
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec(
            "write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=3, max_tokens=100)
        ),
        scripted,
        registry=Registry(tmp_path / "registry.db"),
        run_id="r1",
    )
    assert result.task.stop == "budget_exceeded" and scripted.calls == 2
    assert "known for 1 of 2" in result.task.reason


# ---- D4: several tool calls on one line ------------------------------------------------------------------------------


def test_every_tool_call_on_one_stream_line_counts_toward_the_cap():
    """D4: only the last block of a line reached stop_check, so a line with three calls counted none."""
    adapter = ClaudeCodeAdapter(executable=("unused",), host_fixture=True)
    line = json.dumps(
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a"}},
                    {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "b"}},
                    {"type": "tool_use", "id": "t3", "name": "Read", "input": {"file_path": "c"}},
                    {"type": "text", "text": "done"},
                ],
            },
        }
    )
    seen: list[str] = []

    def emit(kind, data, index):
        return SimpleNamespace(kind=kind, data=data, index=index)

    def stop_check(event):
        seen.append(event.kind)
        return None

    outcome = RunOutcome("completed")
    adapter._handle_line(line, 1, outcome, None, emit, lambda _obj: True, stop_check)
    assert seen == ["tool_use", "tool_use", "tool_use", "text"]


def test_the_first_block_that_trips_the_cap_ends_the_line_with_its_reason():
    adapter = ClaudeCodeAdapter(executable=("unused",), host_fixture=True)
    line = json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
                    {"type": "tool_use", "id": "t2", "name": "Read", "input": {}},
                ]
            },
        }
    )
    calls: list[int] = []

    def stop_check(event):
        calls.append(1)
        return "budget_exceeded" if len(calls) == 2 else None

    reason = adapter._handle_line(
        line,
        1,
        RunOutcome("completed"),
        None,
        lambda kind, data, index: SimpleNamespace(kind=kind, data=data, index=index),
        lambda _obj: True,
        stop_check,
    )
    assert reason == "budget_exceeded"


# ---- D5, D6: a run with no named check ----------------------------------------------------------------------------


def test_a_run_with_no_named_check_is_unverified_even_when_a_generated_property_passes(tmp_path):
    """D5: the property test was recorded as a check, so the checks gate passed with nothing named."""
    target = make_target(tmp_path)
    before = tip(target)
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[], budget=TaskBudget(max_attempts=1)),
        Scripted([(ADD_GOOD, None)], covered_contract(), final_text=""),
        registry=Registry(tmp_path / "registry.db"),
        run_id="r1",
        promote_on_pass=True,
    )
    recorded = [c for c in read_record(result.record_path).payloads("check") if c["passed"]]
    assert recorded and recorded[0]["kind"] == "generated_property"
    named = next(g for g in result.verdict.gates if g.name == "named_check")
    assert named.state == "unverified" and "no check was named" in named.detail
    assert result.task.stop == "not_retriable" and len(result.task.attempts) == 1
    assert result.verdict.outcome == "UNVERIFIED" and result.promoted_commit is None
    assert tip(target) == before


def test_the_owner_command_does_not_lift_the_no_named_check_hold_when_it_recomputes(tmp_path):
    target = make_target(tmp_path)
    run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[], budget=TaskBudget(max_attempts=1)),
        Scripted([(ADD_GOOD, None)], covered_contract(), final_text=""),
        registry=Registry(tmp_path / "registry.db"),
        run_id="r1",
    )
    before = tip(target)
    with pytest.raises(OwnerActionRefused, match="named_check"):
        promote_recorded(tmp_path / "home", "r1", confirmed=True)
    assert tip(target) == before


def test_studios_own_property_run_leaves_nothing_in_the_clone_for_the_next_capture(tmp_path):
    """D6: Hypothesis writes .hypothesis/ into the clone; the next attempt's capture listed it as provider-left."""
    target = make_target(tmp_path)
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
        Scripted([(ADD_GOOD, None)], contract([COMMUTES])),
        registry=Registry(tmp_path / "registry.db"),
        run_id="r1",
    )
    assert any(
        c.get("kind") == "generated_property"
        for c in read_record(result.record_path).payloads("check")
    )
    assert not (result.workspace.path / ".hypothesis").exists()


# ---- D7, D8: promotion into a checkout --------------------------------------------------------------------------------


def _promotable(tmp_path: Path, files: dict[str, str] | None = None):
    target = make_target(tmp_path, files)
    ws = create_run_workspace(target, tmp_path / "runs", "r1")
    return target, ws


def test_promotion_will_not_overwrite_a_locally_excluded_file_it_does_not_list(tmp_path):
    """D7: `git status` does not show a file in .git/info/exclude, so the fast-forward replaced it silently."""
    target, ws = _promotable(tmp_path)
    (target / ".git" / "info" / "exclude").write_text("local_settings.py\n", encoding="utf-8")
    (target / "local_settings.py").write_text("MINE = 1\n", encoding="utf-8")
    (ws.path / "local_settings.py").write_text("PROVIDER = 1\n", encoding="utf-8")
    # the clone does not share the target's exclude file, so the capture records the file as a change
    cap = capture(ws)
    assert "local_settings.py" in cap.changed_files
    before = tip(target)
    with pytest.raises(PromotionRefused, match="overwrite"):
        promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert tip(target) == before
    assert (target / "local_settings.py").read_text(encoding="utf-8") == "MINE = 1\n"


def test_a_checkout_that_cannot_take_the_result_is_a_refusal_not_a_raw_error(tmp_path):
    """D8: a failing smudge filter (LFS is one) raised IsolationError out of promote() instead of refusing."""
    target, ws = _promotable(
        tmp_path, {"README.md": "x\n", ".gitattributes": "*.dat filter=boom\n"}
    )
    git(target, "config", "filter.boom.smudge", "false")
    git(target, "config", "filter.boom.required", "true")
    (ws.path / "blob.dat").write_text("payload\n", encoding="utf-8")
    cap = capture(ws)
    before = tip(target)
    with pytest.raises(PromotionRefused, match="could not take the result"):
        promote(ws, cap, PromotionRequest("PASS", cap.tree_hash))
    assert tip(target) == before


# ---- D10: what the CLI tells a script -----------------------------------------------------------------------------


def _fake_result(over_budget: str | None, outcome: str = "PASS"):
    view = SimpleNamespace(render=lambda: "REVIEW", to_json=lambda: "{}")
    return SimpleNamespace(
        run_id="r1",
        record_path="rec",
        workspace=SimpleNamespace(path="ws"),
        head="h",
        task=SimpleNamespace(stop="passed", reason="ok", over_budget=over_budget),
        promoted_commit=None,
        promotion_refused=None,
        verdict=SimpleNamespace(outcome=outcome),
        view=view,
    )


def _start_args(tmp_path: Path):
    import argparse

    parser = argparse.ArgumentParser()
    cmd.register(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(
        [
            "verified-run",
            "start",
            "--repo",
            str(tmp_path),
            "--request",
            "x",
            "--provider",
            "claude",
            "--model",
            "sonnet",
            "--criterion",
            "The requested function behaves as specified",
            "--no-duplicate-check",
        ]
    )


def test_a_pass_that_was_over_budget_and_not_promoted_does_not_exit_zero(tmp_path, monkeypatch):
    """D10a: `start --promote && deploy` went on although the result stayed unpromoted."""
    monkeypatch.setattr(
        session_module, "run_verified_task", lambda *a, **k: _fake_result("cap 100")
    )
    assert cmd._start(_start_args(tmp_path), tmp_path / "home") == 1
    monkeypatch.setattr(session_module, "run_verified_task", lambda *a, **k: _fake_result(None))
    assert cmd._start(_start_args(tmp_path), tmp_path / "home") == 0


def test_a_record_rewritten_after_promotion_says_the_branch_moved(tmp_path, monkeypatch, capsys):
    """D10b: the CLI said 'nothing was promoted' for a run whose branch had already moved."""

    def raises(*_a, **_k):
        raise RecordRewrittenAfterPromotion("head changed", "abc123")

    monkeypatch.setattr(session_module, "run_verified_task", raises)
    assert cmd._start(_start_args(tmp_path), tmp_path / "home") == 3
    err = capsys.readouterr().err
    assert "WAS already moved to abc123" in err and "nothing was promoted" not in err


def test_the_session_raises_the_after_promotion_error_when_the_record_is_rewritten_between_anchors(
    tmp_path, monkeypatch
):
    target = make_target(tmp_path)
    real_promote = session_module.promote

    def promote_then_rewrite(workspace, cap, request):
        commit = real_promote(workspace, cap, request)
        path = tmp_path / "home" / "records" / "r1" / "evidence.jsonl"
        path.write_bytes(path.read_bytes().replace(b"write add", b"write sub", 1))
        return commit

    monkeypatch.setattr(session_module, "promote", promote_then_rewrite)
    with pytest.raises(RecordRewrittenAfterPromotion) as raised:
        run_verified_task(
            target,
            tmp_path / "home",
            TaskSpec("write add", checks=[ADD_CHECK], budget=TaskBudget(max_attempts=1)),
            Scripted([(ADD_GOOD, None)], contract()),
            registry=Registry(tmp_path / "registry.db"),
            run_id="r1",
            promote_on_pass=True,
        )
    assert raised.value.promoted == tip(target)
