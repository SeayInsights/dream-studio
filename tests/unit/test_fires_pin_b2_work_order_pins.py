"""Fires-tests for five `pin-tests` pins: each plants the drift the pin exists to catch.

A pin passes on a clean tree, so a green run cannot be told from a pin that asserts nothing.
Each node here changes the pinned input (or patches the pinned source to the drifted answer),
calls the pin's OWN test function, and requires that function to FAIL, naming the drift.

    pin:tests/unit/test_milestone_status_vocabulary.py
    pin:tests/unit/test_originating_symptom_is_executable.py
    pin:tests/unit/test_unexecuted_checks_are_declared.py
    pin:tests/unit/test_attachment_pressure_is_relievable.py
    pin:tests/unit/test_graded_range_includes_own_commits.py
"""

from __future__ import annotations

import dataclasses
import re
import sqlite3

import pytest

from tests.unit import test_attachment_pressure_is_relievable as attachment_pin
from tests.unit import test_graded_range_includes_own_commits as range_pin
from tests.unit import test_milestone_status_vocabulary as vocabulary_pin
from tests.unit import test_originating_symptom_is_executable as symptom_pin
from tests.unit import test_unexecuted_checks_are_declared as unexecuted_pin


def test_a_vocabulary_that_omits_a_status_the_projection_writes_fails_the_vocabulary_pin(
    tmp_path, monkeypatch
):
    """Drift: ``deleted`` leaves ``MILESTONE_STATUSES`` while the real projection still writes
    it. The pin drives the real projection over a real migrated database."""
    from core.config.sqlite_bootstrap import bootstrap_database

    monkeypatch.setattr(
        vocabulary_pin,
        "MILESTONE_STATUSES",
        tuple(s for s in vocabulary_pin.MILESTONE_STATUSES if s != "deleted"),
    )
    db_path = tmp_path / "studio.db"
    bootstrap_database(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        with pytest.raises(AssertionError, match=r"projection writes \['deleted'\]"):
            vocabulary_pin.test_the_copies_agree(conn)
    finally:
        conn.close()


def test_a_symptom_gate_that_reads_only_sql_check_lines_fails_the_symptom_pin(
    tmp_path, monkeypatch
):
    """Drift: the original defect. The check-line pattern recognises only ``SQL-CHECK``, so a
    ``TEST-CHECK`` line is read as prose and the gate returns None (a pass)."""
    from core.work_orders import close_gates

    monkeypatch.setattr(close_gates, "_CHECK_LINE", re.compile(r"^(SQL)-CHECK:\s*(.*)$"))
    db = tmp_path / "authority.db"
    sqlite3.connect(str(db)).close()

    with pytest.raises(AssertionError, match="advertised instrument is still inert"):
        symptom_pin.test_a_test_check_is_evaluated_not_skipped(db)


def test_a_verdict_that_drops_which_checks_did_not_run_fails_the_unexecuted_checks_pin(
    monkeypatch,
):
    """Drift: the execution record keeps its ``basis`` but no longer lists WHICH checks were
    not executed, the exact gap WO 23327260 closed."""
    real = unexecuted_pin.record_test_execution

    def basis_only(tasks, results):
        record = real(tasks, results)
        record["unexecuted"] = []
        return record

    monkeypatch.setattr(unexecuted_pin, "record_test_execution", basis_only)

    with pytest.raises(AssertionError, match="which checks did not run must be recorded"):
        unexecuted_pin.test_a_verdict_says_when_its_checks_did_not_run()


def test_a_drain_that_cannot_see_attached_gap_tasks_fails_the_attachment_pressure_pin(
    tmp_path, monkeypatch
):
    """Drift: ``drain-gaps`` is blind to the attached form again (the 317-pending-tasks defect),
    so duplicates across work orders are never planned for cancellation."""
    from core.config.sqlite_bootstrap import bootstrap_database
    from core.work_orders import verify_gaps

    monkeypatch.setattr(verify_gaps, "_attached_drain_plan", lambda conn, project_id: [])
    db_path = tmp_path / "studio.db"
    bootstrap_database(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, status, created_at, updated_at)"
        " VALUES (?, 'Drain', 'active', '2026-09-01T00:00:00Z', '2026-09-01T00:00:00Z')",
        (attachment_pin.PROJECT,),
    )
    try:
        with pytest.raises(AssertionError, match="attached form is invisible again"):
            attachment_pin.test_drain_gaps_sees_attached_tasks(conn)
    finally:
        conn.close()


def test_an_attribution_that_claims_ownership_it_has_no_record_of_fails_the_graded_range_pin(
    tmp_path, monkeypatch
):
    """Drift: a narrowed range with no recorded commit of its own reports ``own_evidence`` True,
    so it reads as ownership (the pre-fix words over an unevidenced set)."""
    from core.config.sqlite_bootstrap import bootstrap_database
    from core.work_orders import range_attribution

    real = range_attribution.Attribution
    monkeypatch.setattr(
        range_attribution,
        "Attribution",
        lambda *a, **kw: dataclasses.replace(real(*a, **kw), own_evidence=True),
    )
    root = tmp_path / "repo"
    root.mkdir()
    range_pin._git(root, "init", "-q")
    range_pin._git(root, "config", "user.email", "t@example.com")
    range_pin._git(root, "config", "user.name", "T")
    for name in ("a", "b", "c"):
        (root / f"{name}.txt").write_text(name, encoding="utf-8")
        range_pin._git(root, "add", ".")
        range_pin._git(root, "commit", "-q", "-m", f"commit {name}")
    db = tmp_path / "studio.db"
    bootstrap_database(db)

    with pytest.raises(AssertionError, match="recorded no commit in range"):
        range_pin.test_a_range_missing_its_own_commits_fails_loudly(root, db)
