"""A defect work order's symptom must be a check that can actually fail.

THE DEFECT, measured 2026-09-08. ``_check_originating_symptom`` iterated the symptom's
lines and ``continue``d past anything not starting with ``SQL-CHECK:``, so the ``TEST-CHECK``
form that CLAUDE.md and the ``--originating-symptom`` help text both advertise was silently
skipped and the gate returned None -- a pass. The advertised instrument did nothing.

What that cost: five defect work orders were registered that day and NOT ONE carried a valid
symptom, because a CODE defect usually has no authority data signature and the only working
instrument read the authority. Two (fc2916a4, 3e4ea639) carried SQL that could never return
a truthy value, making them permanently unclosable -- the unachievable-remedy shape. Three
(d33f9f95, 23327260, 376ec1dd) carried SQL that already passed, so the check discriminated
nothing.

The whole point of a symptom is that it FAILS while the defect is present and PASSES once
fixed. A symptom that can never pass blocks forever; one that already passes is ceremony.
Both are asserted here, because a fix that only added TEST-CHECK support would still accept
either.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from core.work_orders.close_gates import (
    _check_originating_symptom,
    symptom_has_executable_check,
)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "authority.db"
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE widgets (id TEXT, broken INTEGER)")
    conn.execute("INSERT INTO widgets VALUES ('w1', 1)")
    conn.commit()
    conn.close()
    return path


# ── SQL-CHECK, the pre-existing instrument ──────────────────────────────────────


def test_a_satisfied_sql_check_passes(db):
    assert _check_originating_symptom("SQL-CHECK: SELECT COUNT(*) FROM widgets", db) is None


def test_an_unsatisfied_sql_check_blocks(db):
    reason = _check_originating_symptom(
        "SQL-CHECK: SELECT COUNT(*) FROM widgets WHERE id = 'absent'", db
    )
    assert reason is not None
    assert "still failing" in reason


def test_a_broken_sql_check_blocks_rather_than_passing(db):
    """An unrunnable check is not a satisfied one."""
    reason = _check_originating_symptom("SQL-CHECK: SELECT * FROM no_such_table", db)
    assert reason is not None
    assert "SQL-CHECK error" in reason


# ── TEST-CHECK, the advertised instrument that did nothing ──────────────────────


def test_a_test_check_is_evaluated_not_skipped(db):
    """The defect itself. A TEST-CHECK naming a node that cannot run must BLOCK.

    Before the fix this returned None -- the line was skipped as prose and the gate passed,
    so a code defect could carry a symptom that reproduced nothing and close anyway.
    """
    reason = _check_originating_symptom(
        "TEST-CHECK: tests/unit/test_does_not_exist.py::test_nope", db
    )
    assert reason is not None, (
        "a TEST-CHECK naming a nonexistent node passed, so the advertised instrument is"
        " still inert"
    )
    # It must have been RUN and failed -- not refused as an unknown kind. Asserting only
    # `"TEST-CHECK" in reason` could not tell those apart: dropping TEST from the supported
    # kinds makes the line unrecognised, and THAT message also contains "TEST-CHECK", so
    # this test passed under a mutation that removed the very support it exists to prove.
    assert "still failing" in reason, reason
    assert "unrecognised" not in reason, (
        "the line was refused as an unknown kind rather than evaluated, so TEST-CHECK"
        " support is not actually wired"
    )


def test_a_passing_test_check_passes(db):
    """The control: without it, every assertion above would hold against a symptom check
    that blocked unconditionally."""
    reason = _check_originating_symptom(
        "TEST-CHECK: tests/unit/test_originating_symptom_is_executable.py"
        "::test_a_satisfied_sql_check_passes",
        db,
    )
    assert reason is None, reason


# ── unrecognised kinds fail closed ──────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["API", "FOO", "GREP"])
def test_an_unrecognised_check_kind_fails_closed(db, kind):
    """run_executable_checks already refuses an unknown *-CHECK token. This path passed it.

    API-CHECK is real elsewhere and simply not runnable here, which is the case most likely
    to be written by mistake -- so it must refuse rather than silently skip.
    """
    reason = _check_originating_symptom(f"{kind}-CHECK: whatever", db)
    assert reason is not None
    assert "unrecognised check kind" in reason


def test_a_malformed_token_is_read_as_prose(db):
    """Verified by calling it, because an earlier docstring claimed the opposite.

    `SQLCHECK:` and `SQL_CHECK:` do not match the line pattern at all, so they are prose and
    pass. Catching them would need the pattern to guess at intent; a symptom with no
    recognisable check is instead reported as carrying no executable evidence.
    """
    assert _check_originating_symptom("SQLCHECK: SELECT 1", db) is None
    assert _check_originating_symptom("SQL_CHECK: SELECT 1", db) is None
    assert not symptom_has_executable_check("SQLCHECK: SELECT 1")


# ── prose-only symptoms stay closable, and stay visible ─────────────────────────


def test_a_prose_only_symptom_passes(db):
    """A code defect may legitimately have no executable signature, and a fabricated check
    is worse than none -- two work orders were made permanently unclosable by one. So prose
    passes."""
    prose = (
        "NO SQL SYMPTOM: this is a code defect with no authority data signature, and a"
        " fabricated symptom is worse than none."
    )
    assert _check_originating_symptom(prose, db) is None


def test_a_prose_only_symptom_is_reported_as_carrying_no_check(db):
    """...but it must not be indistinguishable from a satisfied one.

    Otherwise "the symptom passed" means both "the root cause is fixed" and "nobody
    checked", which is the silence this whole registry exists to end.
    """
    assert symptom_has_executable_check("NO SQL SYMPTOM: no data signature exists") is False
    assert symptom_has_executable_check("SQL-CHECK: SELECT 1") is True
    assert symptom_has_executable_check("TEST-CHECK: tests/unit/test_x.py::test_y") is True
    assert symptom_has_executable_check("") is False


def test_a_mixed_symptom_evaluates_the_check_and_ignores_the_prose(db):
    symptom = (
        "Context: the widget ledger stopped counting.\n"
        "SQL-CHECK: SELECT COUNT(*) FROM widgets WHERE id = 'absent'\n"
        "Further notes that are not a check."
    )
    reason = _check_originating_symptom(symptom, db)
    assert reason is not None and "still failing" in reason


def test_the_first_failing_check_is_the_one_reported(db):
    """Several checks, and the reason names the one that failed rather than the last line."""
    symptom = (
        "SQL-CHECK: SELECT COUNT(*) FROM widgets\n"
        "SQL-CHECK: SELECT COUNT(*) FROM widgets WHERE id = 'absent'\n"
    )
    reason = _check_originating_symptom(symptom, db)
    assert reason is not None
    assert "absent" in reason


# ── a symptom TEST-CHECK runs with the project's OWN runner, at every call site ─────────
#
# THE DEFECT, measured 2026-12-15 closing a Dream Command work order whose symptom was
# ``TEST-CHECK: src-tauri/tests/gate_policy.rs``. That project declares its runner in
# ``.dream-studio/standards.yml`` (``test.with_target``). ``_check_originating_symptom``
# already accepts ``project_root`` and hands it to the executor, which is what picks the
# project's runner -- but ``close_work_order`` and ``evaluate_wo_outcome`` both called it
# WITHOUT one. With no root the executor falls back to pytest on a file pytest cannot
# read, so the check exited 1 whatever the code did, and ``evaluate_wo_outcome`` then
# reopened the work order 0.1 s after a forced close ("symptom regressed after close").
# The criteria gate beside it already passes the root, so the two checks disagreed about
# which repository a work order lives in.
#
# The stub runner exits 0 only for the target ``t_ok`` and would not exist under pytest,
# so a pass proves the project's runner ran and a fail proves it did not.


def _project_with_a_declared_runner(tmp_path: Path) -> Path:
    import json
    import sys

    repo = tmp_path / "external_repo"
    (repo / ".dream-studio").mkdir(parents=True)
    (repo / "runner.py").write_text(
        "import sys\nsys.exit(0 if sys.argv[1] == 't_ok' else 1)\n", encoding="utf-8"
    )
    command = f'"{Path(sys.executable).as_posix()}" runner.py {{target}}'
    (repo / ".dream-studio" / "standards.yml").write_text(
        f"test:\n  command: stub-runner\n  with_target: {json.dumps(command)}\n",
        encoding="utf-8",
    )
    return repo


def _authority_with_a_symptom(
    tmp_path: Path, repo: Path, symptom: str, status: str
) -> tuple[Path, str]:
    from core.config.sqlite_bootstrap import bootstrap_database

    db_path = tmp_path / "state" / "studio.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_database(db_path)
    now = "2026-01-01T00:00:00.000000+00:00"
    project, milestone, wo = "p-symptom-root", "m-symptom-root", "wo-symptom-root"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO business_projects (project_id,name,description,status,project_path,"
        "created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
        (project, "Ext", "", "active", str(repo), now, now),
    )
    conn.execute(
        "INSERT INTO business_milestones (milestone_id,project_id,title,status,order_index,"
        "created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
        (milestone, project, "M", "active", 1, now, now),
    )
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id,project_id,milestone_id,title,"
        "description,work_order_type,status,originating_symptom,sequence_order,created_at,"
        "updated_at,last_updated_at) VALUES (?,?,?,?,?,?,?,?,1,?,?,?)",
        (wo, project, milestone, "T", "d", "infrastructure", status, symptom, now, now, now),
    )
    conn.execute(
        "INSERT INTO business_tasks (task_id,work_order_id,project_id,title,status,"
        "acceptance_criteria,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
        ("t-symptom-root", wo, project, "task", "complete", "SQL-CHECK: SELECT 1", now, now),
    )
    conn.commit()
    conn.close()
    return db_path, wo


def test_symptom_test_check_uses_project_runner_when_it_is_given_the_root(db, tmp_path):
    repo = _project_with_a_declared_runner(tmp_path)

    assert _check_originating_symptom("TEST-CHECK: t_ok", db, project_root=repo) is None
    reason = _check_originating_symptom("TEST-CHECK: t_bad", db, project_root=repo)
    assert (
        reason is not None and "still failing" in reason
    ), "the project's runner must be able to FAIL the check, or a pass proves nothing"


def test_symptom_test_check_uses_project_runner_in_the_outcome_eval(tmp_path):
    from core.eval.runner_outcome import evaluate_wo_outcome

    repo = _project_with_a_declared_runner(tmp_path)
    db_path, wo = _authority_with_a_symptom(tmp_path, repo, "TEST-CHECK: t_ok", "closed")

    outcome = evaluate_wo_outcome(wo, db_path=db_path, symptom_only=True)

    assert outcome["passed"] is True, (
        f"the outcome eval ran the symptom without the work order's project root and so "
        f"with pytest, which would reopen a work order whose real check passes: {outcome}"
    )


def test_symptom_test_check_uses_project_runner_at_close(tmp_path):
    from unittest.mock import MagicMock, patch

    from core.work_orders.close import close_work_order

    repo = _project_with_a_declared_runner(tmp_path)
    db_path, wo = _authority_with_a_symptom(tmp_path, repo, "TEST-CHECK: t_ok", "pushed")

    fake_paths = MagicMock()
    fake_paths.sqlite_path = db_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        result = close_work_order(work_order_id=wo, source_root=tmp_path)

    failures = result.get("failures", [])
    assert not any(
        "originating_symptom" in f for f in failures
    ), f"close ran the symptom check without the project root: {failures}"


def test_symptom_test_check_uses_project_runner_at_close_and_a_failing_target_still_blocks(
    tmp_path,
):
    """The other direction: the project's runner can FAIL the symptom at close, so the pass
    in the test above is the runner's verdict and not a symptom gate that never fires."""
    from unittest.mock import MagicMock, patch

    from core.work_orders.close import close_work_order

    repo = _project_with_a_declared_runner(tmp_path)
    db_path, wo = _authority_with_a_symptom(tmp_path, repo, "TEST-CHECK: t_bad", "pushed")

    fake_paths = MagicMock()
    fake_paths.sqlite_path = db_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        result = close_work_order(work_order_id=wo, source_root=tmp_path)

    assert result["ok"] is False
    assert any("originating_symptom" in f and "t_bad" in f for f in result.get("failures", []))
