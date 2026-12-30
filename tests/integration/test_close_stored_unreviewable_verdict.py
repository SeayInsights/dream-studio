"""A stored UNREVIEWABLE verdict is waived at close exactly like the inline one.

THE DEFECT (work order e8d5a9f6). When ``close`` runs verify inline and the graders time
out, the verdict is stored as the singleton ``review_verdict`` (passed false, unreviewable
true) and the close waives it, provided the acceptance criteria pass. That waiver keyed on
``_verify_ran``, which is True only in the call that produced the verdict. The next close
-- after ``affirm-impact``, say -- found a fresh stored verdict, did not re-run verify, and
the ``independent_review`` gate refused with the same unreviewable verdict the first close
had waived. Only ``attest`` or ``--force`` were left, and both certify without a review.

These tests close a work order TWICE with an unreviewable verdict in between, through the
real ``close_work_order`` and a verdict written by the real ``_persist_review_verdict``
(so the provenance envelope the gate demands is present).

The other direction is asserted as hard as this one: a verdict that FAILED on substance, a
stale verdict, a failing acceptance criterion, and an escalated work order must all still
block -- a waiver that covered those would be the false-done the gate exists to prevent.
"""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.config.sqlite_bootstrap import bootstrap_database
from core.work_orders.close_gates import UNREVIEWABLE_VERDICT_PREFIX
from core.work_orders.close_main import waive_stored_unreviewable_verdict
from tests.helpers.independent_runner import as_independent_verifier

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-01-01T00:00:00.000000Z"
_TRIVIAL_PASS_NODE = "tests/fixtures/trivial_pass_test.py::test_trivial_always_passes"

_UNREVIEWABLE_VERDICT = {
    "passed": False,
    "unreviewable": True,
    "unreviewable_graders": ["completion", "quality"],
    "unreviewable_reason": (
        "independent review unreviewable: grader(s) [completion, quality] did not produce a"
        " verdict -- claude --print timed out after 360 seconds"
    ),
    "scores": {"completion_score": 0.0, "composite_score": 0.0},
    "gaps": [],
    "spawned_work_orders": [],
}

_FAILED_VERDICT = {
    "passed": False,
    "summary": "task 1 ships untested",
    "scores": {"completion_score": 0.4, "composite_score": 0.4},
    "gaps": [],
    "spawned_work_orders": [],
}


@contextmanager
def _patch_db(db_path: Path):
    fake_paths = MagicMock()
    fake_paths.sqlite_path = db_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        yield


def _seed(tmp_path: Path, *, acceptance_criteria: str) -> tuple[Path, str, str]:
    db_path = tmp_path / "state" / "studio.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_database(db_path)
    project_id, milestone_id, work_order_id = (str(uuid.uuid4()) for _ in range(3))
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, created_at,"
        " updated_at) VALUES (?,?,?,?,?,?)",
        (project_id, "Test", "", "active", NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones (milestone_id, project_id, title, status, order_index,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        (milestone_id, project_id, "M1", "active", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
        " description, work_order_type, status, sequence_order, created_at, updated_at,"
        " last_updated_at) VALUES (?,?,?,?,?,?,'pushed',1,?,?,?)",
        (work_order_id, project_id, milestone_id, "Test WO", "desc", "cleanup", NOW, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description,"
        " acceptance_criteria, status, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,'complete',?,?)",
        (
            str(uuid.uuid4()),
            work_order_id,
            project_id,
            "T1",
            "desc",
            acceptance_criteria,
            NOW,
            NOW,
        ),
    )
    conn.commit()
    conn.close()
    return db_path, project_id, work_order_id


def _store_verdict(db_path: Path, work_order_id: str, verdict: dict, planning_root: Path) -> None:
    from core.work_orders.verify_persist import _persist_review_verdict

    _persist_review_verdict(
        work_order_id,
        {"work_order_id": work_order_id, **verdict},
        planning_root=planning_root,
        db_path=db_path,
    )


def _close(db_path: Path, work_order_id: str, tmp_path: Path, **kw):
    from core.work_orders.close import close_work_order

    with _patch_db(db_path):
        return close_work_order(
            work_order_id=work_order_id,
            source_root=REPO_ROOT,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            **kw,
        )


_PASSING_AC = f"TEST-CHECK: {_TRIVIAL_PASS_NODE}"


def test_a_later_close_honours_a_stored_unreviewable_verdict(tmp_path: Path, monkeypatch) -> None:
    """The reported scenario: close, blocked on something else, close again."""
    db_path, _project, wo = _seed(tmp_path, acceptance_criteria=_PASSING_AC)
    as_independent_verifier(monkeypatch, db_path, wo)
    _store_verdict(db_path, wo, _UNREVIEWABLE_VERDICT, tmp_path / "planning")

    result = _close(db_path, wo, tmp_path)

    assert result["ok"] is True, f"a stored unreviewable verdict blocked the close: {result}"
    assert result["status"] == "closed"
    # Certification is withheld, not asserted: the close must say the review never ran.
    assert "verify_warning" in result, "an uncertified close must say it was uncertified"
    assert "unreviewable" in result["verify_warning"].lower()


def test_closing_twice_with_an_unreviewable_verdict_between_them(
    tmp_path: Path, monkeypatch
) -> None:
    """First close blocked by an unrelated gate, verdict stored, second close passes."""
    db_path, _project, wo = _seed(tmp_path, acceptance_criteria=_PASSING_AC)
    as_independent_verifier(monkeypatch, db_path, wo)
    # First close: a task is not done -> blocked on tasks_done, not on the review.
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE business_tasks SET status='pending' WHERE work_order_id=?", (wo,))
    conn.commit()
    conn.close()
    _store_verdict(db_path, wo, _UNREVIEWABLE_VERDICT, tmp_path / "planning")
    first = _close(db_path, wo, tmp_path)
    assert first["ok"] is False
    assert any(f.startswith("tasks_done") for f in first["failures"])

    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE business_tasks SET status='complete' WHERE work_order_id=?", (wo,))
    conn.commit()
    conn.close()
    second = _close(db_path, wo, tmp_path)

    assert second["ok"] is True, f"the second close refused the stored verdict: {second}"


def test_a_stored_unreviewable_verdict_does_not_waive_a_failing_criterion(tmp_path: Path) -> None:
    db_path, _project, wo = _seed(
        tmp_path,
        acceptance_criteria="SQL-CHECK: SELECT 1 WHERE EXISTS (SELECT 1 FROM business_projects"
        " WHERE project_id='impossible-id-xyz')",
    )
    _store_verdict(db_path, wo, _UNREVIEWABLE_VERDICT, tmp_path / "planning")

    result = _close(db_path, wo, tmp_path)

    assert result["ok"] is False
    assert any("executable_ac" in f for f in result["failures"])


def test_a_stored_verdict_that_failed_on_substance_still_blocks(tmp_path: Path) -> None:
    """The false-done guard: only an unreviewable verdict is waived, never a failed one."""
    db_path, _project, wo = _seed(tmp_path, acceptance_criteria=_PASSING_AC)
    _store_verdict(db_path, wo, _FAILED_VERDICT, tmp_path / "planning")

    result = _close(db_path, wo, tmp_path)

    assert result["ok"] is False
    assert any("review failed" in f for f in result["failures"]), result["failures"]


# ---- the waiver itself, with every input it keys on ---------------------------------


_REAL = f"{UNREVIEWABLE_VERDICT_PREFIX} grader(s) [completion] did not produce a verdict"
_STALE = "independent_review: verdict is stale -- 2 commits landed after it was written"
_FAILED = "independent_review: review failed [quality 0.4] -- task 1 ships untested."
_OTHER = "tasks_done: 3 task(s) not marked done"


def test_waives_only_the_unreviewable_verdict_when_criteria_pass() -> None:
    remaining, waived = waive_stored_unreviewable_verdict(
        [_REAL, _STALE, _FAILED, _OTHER], ac_failures=[], escalated=False
    )
    assert waived == [_REAL]
    assert remaining == [_STALE, _FAILED, _OTHER]


def test_no_waiver_while_a_criterion_fails() -> None:
    failures = [_REAL, "executable_ac: TEST-CHECK 'x' FAILED"]
    remaining, waived = waive_stored_unreviewable_verdict(
        failures, ac_failures=["executable_ac: TEST-CHECK 'x' FAILED"], escalated=False
    )
    assert waived == []
    assert remaining == failures


def test_no_waiver_for_an_escalated_work_order() -> None:
    """Re-close after escalation demands a genuine passing review."""
    remaining, waived = waive_stored_unreviewable_verdict([_REAL], ac_failures=[], escalated=True)
    assert waived == []
    assert remaining == [_REAL]


def test_the_prefix_is_what_the_gate_actually_emits(tmp_path: Path) -> None:
    """The waiver keys on a string the gate emits. Drive the gate and compare, so renaming
    the message in one place cannot silently turn the waiver into a no-op."""
    from core.work_orders.close_gates import run_gate_check

    db_path, project_id, wo = _seed(tmp_path, acceptance_criteria=_PASSING_AC)
    _store_verdict(db_path, wo, _UNREVIEWABLE_VERDICT, tmp_path / "planning")
    conn = sqlite3.connect(str(db_path))
    try:
        ok, reason = run_gate_check(
            "independent_review",
            planning_root=tmp_path / "planning",
            work_order_id=wo,
            project_id=project_id,
            conn=conn,
            db_path=db_path,
        )
    finally:
        conn.close()
    assert ok is False
    assert reason.startswith(UNREVIEWABLE_VERDICT_PREFIX), reason
