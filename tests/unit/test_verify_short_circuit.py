"""A deterministic failure ends verify before the paid graders run (work order 78881aa0, task dffaa0e4).

When the work order's own executable acceptance checks have already run and one failed, that is the verdict; the
completion, correctness, quality and falsification graders would be paid for a run that cannot pass.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from core.work_orders.artifacts import get_wo_artifact
from core.work_orders.verify_git import deterministic_failures
from tests.unit.test_verify_authority_gate import _make_db, _make_git_repo, _patch_db, _seed_wo

PASSING = "SQL-CHECK: SELECT 1"
FAILING = "SQL-CHECK: SELECT 1 WHERE 0"


def test_only_failed_checks_are_deterministic_failures():
    results = {
        "T1": [
            {"kind": "SQL-CHECK", "expr": "SELECT 1", "passed": True},
            {"kind": "TEST-CHECK", "expr": "tests/x.py::t", "passed": False, "error": "exit 1"},
        ],
        "T2": [{"kind": "FROB-CHECK", "expr": "z", "passed": False, "error": "Unknown check kind"}],
    }
    found = deterministic_failures(results)
    assert [(f["task"], f["kind"], f["expr"]) for f in found] == [
        ("T1", "TEST-CHECK", "tests/x.py::t"),
        ("T2", "FROB-CHECK", "z"),
    ]
    assert (
        deterministic_failures({"T1": [{"kind": "SQL-CHECK", "expr": "s", "passed": True}]}) == []
    )
    # A check that never reached the work, or could not be executed, says nothing about the work.
    inconclusive = {
        "T1": [
            {"kind": "TEST-CHECK", "expr": "a", "passed": False, "unaddressed": True},
            {"kind": "TEST-CHECK", "expr": "b", "passed": False, "executed": False},
        ]
    }
    assert deterministic_failures(inconclusive) == []
    assert deterministic_failures(None) == [] and deterministic_failures({}) == []


@pytest.fixture
def graders(monkeypatch):
    """Every grader call is recorded and answered by the canned mock graders."""
    monkeypatch.setenv("DREAM_STUDIO_VERIFY_MOCK", "1")
    monkeypatch.setattr("core.work_orders.verify_git._collect_git_commits", lambda *a, **k: None)
    import core.work_orders.verify_graders as vg

    real = vg._run_graders_parallel
    calls: list[list[str]] = []

    def spy(prompts):
        calls.append(sorted(prompts))
        return real(prompts)

    monkeypatch.setattr(vg, "_run_graders_parallel", spy)
    return calls


def _verify(tmp_path: Path, ac: str):
    repo = _make_git_repo(tmp_path, ["chore: unrelated squash commit (#999)"])
    db_path = _make_db(tmp_path)
    wo_id = str(uuid.uuid4())
    _seed_wo(db_path, work_order_id=wo_id, title="WO-DOOMED - x", ac=ac)
    with _patch_db(db_path):
        from core.work_orders.verify import verify_work_order

        result = verify_work_order(
            work_order_id=wo_id,
            source_root=repo,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
        )
    stored = get_wo_artifact(wo_id, "review_verdict", db_path=db_path)
    return result, (json.loads(stored) if stored else None)


def test_a_failed_acceptance_check_fails_verify_without_calling_any_grader(tmp_path, graders):
    result, verdict = _verify(tmp_path, PASSING + "\n" + FAILING)
    assert graders == [], "the graders were run for a work order that already failed a check"
    assert result["ok"] is True and result["passed"] is False
    assert result["short_circuited"] is True and not result.get("unreviewable")
    assert result["scores"]["composite_score"] == 0.0
    assert FAILING.split(": ", 1)[1] in result["summary"] and "SQL-CHECK" in result["summary"]
    assert result["spawned_work_orders"] == [] and result["gaps"] == []
    assert result["verdict_path"] is None and verdict is not None  # stored in the authority
    assert verdict["passed"] is False and verdict["short_circuited"] is True
    assert verdict["graders_skipped"] == ["completion", "correctness", "quality", "falsification"]
    assert [f["kind"] for f in verdict["deterministic_failures"]] == ["SQL-CHECK"]


def test_when_every_check_passes_the_graders_still_run(tmp_path, graders):
    result, _verdict = _verify(tmp_path, PASSING)
    assert len(graders) == 1 and {"completion", "correctness", "quality"} <= set(graders[0])
    assert not result.get("short_circuited")


def test_the_stored_verdict_reads_as_a_review_failure_at_the_close_gate(tmp_path, graders):
    from core.work_orders.close_shared import verdict_evidence

    _result, verdict = _verify(tmp_path, PASSING + "\n" + FAILING)
    summary, _reasons = verdict_evidence(verdict)
    assert "executable acceptance check(s) of this work order failed" in summary
