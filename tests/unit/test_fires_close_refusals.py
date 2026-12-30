"""Fires-tests for the close path: each plants a violation and sees the real guard refuse it.

Rules covered (canonical/rules.yml):

* a-work-order-closes-only-over-finished-tasks -- a task that is not done refuses the close.
* a-work-order-is-not-done-until-main-is-green -- a known-red default branch refuses the close.

Both drive ``close_work_order``, the one chokepoint the CLI and the loop share, over a
bootstrapped temp authority. The projection tick and the path resolver are pointed at the
temp database; the gates themselves are the real ones.
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from unittest.mock import patch

from core.work_orders.close_gates import _check_tasks_done
from tests.helpers.independent_runner import as_independent_verifier
from tests.integration.test_tasks_done_gate import (
    _PASS_AC,
    _add_task,
    _make_db,
    _patch_close_runtime,
    _seed,
    _wo_status,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _seeded_work_order(tmp_path: Path):
    db_path = _make_db(tmp_path)
    project_id = str(uuid.uuid4())
    milestone_id = str(uuid.uuid4())
    work_order_id = str(uuid.uuid4())
    _seed(db_path, project_id=project_id, milestone_id=milestone_id, work_order_id=work_order_id)
    return db_path, project_id, work_order_id


def test_a_task_that_is_not_done_is_refused_by_the_tasks_done_check(tmp_path):
    db_path, project_id, work_order_id = _seeded_work_order(tmp_path)
    _add_task(
        db_path,
        work_order_id=work_order_id,
        project_id=project_id,
        title="Finished task",
        status="complete",
    )
    _add_task(
        db_path,
        work_order_id=work_order_id,
        project_id=project_id,
        title="Unfinished task",
        status="pending",
    )

    conn = sqlite3.connect(str(db_path))
    try:
        failures = _check_tasks_done(conn, work_order_id)
    finally:
        conn.close()

    assert len(failures) == 1, failures
    assert failures[0].startswith("tasks_done: 1 task(s) not marked done")
    assert "Unfinished task" in failures[0]
    assert "Finished task" not in failures[0], "the finished task must not be named"


def test_close_refuses_a_work_order_with_an_unfinished_task_and_leaves_it_pushed(tmp_path):
    from core.work_orders.close import close_work_order

    db_path, project_id, work_order_id = _seeded_work_order(tmp_path)
    _add_task(
        db_path,
        work_order_id=work_order_id,
        project_id=project_id,
        title="Done with a check",
        status="complete",
        acceptance_criteria=_PASS_AC.format(pid=project_id),
    )
    _add_task(
        db_path,
        work_order_id=work_order_id,
        project_id=project_id,
        title="Nobody finished this",
        status="in_progress",
    )

    with _patch_close_runtime(db_path):
        result = close_work_order(
            work_order_id=work_order_id,
            source_root=REPO_ROOT,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            force=False,
        )

    assert result["ok"] is False, result
    refused = [f for f in result["failures"] if f.startswith("tasks_done")]
    assert refused and "Nobody finished this" in refused[0], result["failures"]
    assert _wo_status(db_path, work_order_id) == "pushed"


def test_close_refuses_while_the_default_branch_is_known_red(tmp_path, monkeypatch):
    from core.work_orders.close import close_work_order

    db_path, project_id, work_order_id = _seeded_work_order(tmp_path)
    _add_task(
        db_path,
        work_order_id=work_order_id,
        project_id=project_id,
        title="All done",
        status="complete",
        acceptance_criteria=_PASS_AC.format(pid=project_id),
    )
    # The work lands in the project's checkout; a directory with a .git entry is one.
    checkout = tmp_path / "project-checkout"
    (checkout / ".git").mkdir(parents=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE business_projects SET project_path = ? WHERE project_id = ?",
            (str(checkout), project_id),
        )
        conn.commit()
    finally:
        conn.close()

    red = {"status": "failure", "sha": "abc1234"}
    # The task's check passes, so who ran it matters (rule tests-run-by-a-different-agent); this
    # test is about the red main, so the runner is an independent launched verifier.
    as_independent_verifier(monkeypatch, db_path, work_order_id)
    with (
        _patch_close_runtime(db_path),
        patch("core.health.main_ci.main_ci_status", return_value=red) as asked,
    ):
        result = close_work_order(
            work_order_id=work_order_id,
            source_root=REPO_ROOT,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
            force=False,
        )

    assert asked.called, "close never asked whether main was green"
    assert asked.call_args.kwargs["repo_root"] == checkout
    assert result["ok"] is False, result
    assert result["failures"] == ["main_ci_green"]
    assert "main is RED" in result["error"]
    assert result["main_ci"]["status"] == "failure"
    assert _wo_status(db_path, work_order_id) == "pushed"
