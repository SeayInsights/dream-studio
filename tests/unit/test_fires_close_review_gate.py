"""Fires-tests for the independent-review close gate: what it refuses, and what a flag may waive.

Two rules, one gate (``core/work_orders/close_gates.py`` and ``close_main.py``):

* ``a-refusal-names-what-objected`` -- the REAL ``run_gate_check("independent_review")`` is given a
  stored, enveloped verdict that failed. The only prose in it belongs to the role that passed;
  the objection lives in a failing role's ``violations``. The refusal must carry the score line
  (weakest role first) and the objection, not only the passing role's paragraph.
* ``a-bypass-flag-must-reach-the-gate-it-names`` -- the REAL ``close_work_order`` is run against a
  work order whose type declares ``independent_review`` as its post-gate (the population that
  ``--skip-verify`` was inert for). An UNREVIEWABLE stored verdict is refused without the flag
  and waived with it; a FAILED verdict is refused with the flag too. Nothing is stubbed except
  where the installed runtime paths point (at a temporary authority).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.config.sqlite_bootstrap import bootstrap_database
from core.work_orders.artifacts import set_wo_artifact
from core.work_orders.close import close_work_order
from core.work_orders.close_gates import run_gate_check

_NOW = "2026-12-01T00:00:00+00:00"


def _authority(tmp_path: Path, *, wo_type: str = "infrastructure", ac: str = "SQL-CHECK: SELECT 1"):
    db_path = tmp_path / "state" / "studio.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_database(db_path)
    project_id, milestone_id, wo_id = (str(uuid.uuid4()) for _ in range(3))
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, created_at,"
        " updated_at) VALUES (?,?,?,?,?,?)",
        (project_id, "Test", "", "active", _NOW, _NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones (milestone_id, project_id, title, status, order_index,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        (milestone_id, project_id, "M1", "active", 1, _NOW, _NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
        " description, work_order_type, status, sequence_order, created_at, updated_at,"
        " last_updated_at) VALUES (?,?,?,?,?,?,'pushed',1,?,?,?)",
        (wo_id, project_id, milestone_id, "Test WO", "d", wo_type, _NOW, _NOW, _NOW),
    )
    conn.execute(
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description,"
        " acceptance_criteria, status, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,'complete',?,?)",
        (str(uuid.uuid4()), wo_id, project_id, "T1", "do", ac, _NOW, _NOW),
    )
    conn.commit()
    conn.close()
    return db_path, wo_id


def _store_verdict(db_path: Path, wo_id: str, verdict: dict) -> None:
    set_wo_artifact(
        wo_id,
        "review_verdict",
        json.dumps(verdict),
        db_path=db_path,
        generator="ds work-order verify",
        project_root=Path("."),
    )


# --- a-refusal-names-what-objected -------------------------------------------------------

_OBJECTION = "the new entry declares payload_required_keys but no fixture was updated"


def test_a_failed_review_refusal_names_the_role_its_score_and_one_objection(tmp_path):
    db_path, wo_id = _authority(tmp_path)
    _store_verdict(
        db_path,
        wo_id,
        {
            "passed": False,
            "scores": {
                "completion_score": 1.0,
                "correctness_score": 0.786,
                "quality_score": 0.62,
                "composite_score": 0.8598,
            },
            # The only prose belongs to the role that PASSED ...
            "completion": {"passed": True, "summary": "Both tasks are implemented end-to-end."},
            # ... and the objections are recorded by the roles that failed, with no summary.
            "correctness": {
                "violations": [
                    {
                        "rule": "Rule 1: TEST COVERAGE",
                        "file": "config/registry.py",
                        "line": "182",
                        "detail": _OBJECTION,
                    }
                ]
            },
            "quality": {"violations": []},
        },
    )
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        passed, reason = run_gate_check(
            "independent_review",
            planning_root=tmp_path / "planning",
            work_order_id=wo_id,
            project_id="",
            conn=conn,
            db_path=db_path,
        )
    finally:
        conn.close()

    assert passed is False
    assert reason.startswith("independent_review: review failed"), reason
    # which role objected and how it scored, weakest first
    assert "[quality 0.62, correctness 0.79, completion 1.00 (composite 0.86)]" in reason, reason
    # one concrete objection, with where it is
    assert f"First objection (config/registry.py:182): {_OBJECTION}" in reason, reason


# --- a-bypass-flag-must-reach-the-gate-it-names ------------------------------------------


@contextmanager
def _installed_paths_at(db_path: Path):
    fake_paths = MagicMock()
    fake_paths.sqlite_path = db_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        yield


def _close(tmp_path: Path, verdict: dict, *, skip_verify: bool) -> list[str]:
    """Close a post-gate-is-independent_review work order whose acceptance check FAILS.

    The failing check is deliberate: a stored UNREVIEWABLE verdict is otherwise waived by the
    separate stored-verdict rule whenever every criterion passes, which would hide whether the
    flag reached the gate. With one failing, only ``--skip-verify`` can remove the verdict's
    failure, and the other gates must keep reporting theirs.
    """
    db_path, wo_id = _authority(tmp_path, ac="SQL-CHECK: SELECT 0")
    _store_verdict(db_path, wo_id, verdict)
    with _installed_paths_at(db_path):
        result = close_work_order(
            work_order_id=wo_id,
            source_root=tmp_path,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            skip_verify=skip_verify,
        )
    assert result["ok"] is False, result
    return list(result.get("failures", []))


_UNREVIEWABLE = {
    "passed": False,
    "unreviewable": True,
    "unreviewable_reason": "grader hit its session limit",
}
_FAILED = {"passed": False, "summary": "task 1 ships untested"}


def test_skip_verify_removes_an_unreviewable_verdict_from_a_post_gate_close(tmp_path):
    refused = _close(tmp_path / "without", _UNREVIEWABLE, skip_verify=False)
    assert any(f.startswith("independent_review: unreviewable") for f in refused), refused

    waived = _close(tmp_path / "with", _UNREVIEWABLE, skip_verify=True)
    assert not any(f.startswith("independent_review") for f in waived), waived
    # the flag names the review, not the other gates
    assert any(f.startswith("executable_ac") for f in waived), waived


def test_skip_verify_does_not_remove_a_failed_review_from_a_post_gate_close(tmp_path):
    failures = _close(tmp_path, _FAILED, skip_verify=True)
    assert any(
        f.startswith("independent_review: review failed") and "task 1 ships untested" in f
        for f in failures
    ), failures
