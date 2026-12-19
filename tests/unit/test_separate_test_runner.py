"""WO-SEPARATE-TEST-RUNNER: the substrate enforces who may certify a test result.

Operator directive 2026-08-20: "test and evals should always be ran by a separate
agent. never by the same one that did the work." Then the correction that shaped
this work order: "the dream studio substrate should enforce the ruling ... anything
that is taken as a directive and added locally will fail when someone else deploys
dream studio. dream studio should work out of the box for every user."

So none of this may live in operator-local state. Every mechanism here ships in the
repo — `canonical/` (which projects to every install), the gates, the engine — and
`test_enforcement_needs_no_operator_local_state` is the assertion that keeps it
that way.

THE EVIDENCE IS FROM THE SAME DAY AND IT IS MINE. WO-VERDICT-PARTIAL-WRITE task 3
made `independent_review` report UNREVIEWABLE for any verdict with `passed=False`
and no top-level `summary` / `failure_reasons`. Real verdicts carry NEITHER key:
the prose is under `completion.summary`, the findings under `gaps` /
`spawned_work_orders`. Every genuinely failing verdict would have been softened to
"incomplete record — re-run verify", hiding real gaps behind a retry prompt.
Fourteen of my own tests passed, because they asserted a verdict shape I invented
rather than one read from disk.

A green suite run by its author is agreement, not evidence.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import uuid
import pathlib
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from core.gates.merge_readiness import merge_readiness
from core.work_orders.close_gates import run_gate_check
from core.work_orders.verify_executor import _run_one_test_check, record_test_execution

_REPO = Path(__file__).resolve().parents[2]
_CANONICAL = _REPO / "canonical" / "skills"
_PROJECTED = _REPO / "dist" / "plugin" / "skills"

# Commands chosen for portability across the three CI platforms: git is present on
# all of them, `--version` needs no repository, and an unknown long option is a
# non-zero exit on every git build.
_PASSING_CMD = "cmd: git --version"
_FAILING_CMD = "cmd: git --no-such-flag-here"
_PASSING_AC = f"TEST-CHECK: {_PASSING_CMD}"
# A check that cannot START — the honest "nothing ran" case, distinct from a
# check that ran and failed.
_UNRUNNABLE_AC = "TEST-CHECK: cmd: ds-no-such-binary-a1b2c3"
_FAILING_AC = f"TEST-CHECK: {_FAILING_CMD}"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "state" / "studio.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_database(path)
    return path


def _wo_with_acs(db: Path, acceptance_criteria: list[str | None]) -> str:
    """A work order whose tasks carry the given acceptance criteria, one per task."""
    project_id, wo_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = "2026-08-20T00:00:00+00:00"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, project_path, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (project_id, "P", "", "active", str(db.parent.parent), now, now),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, work_order_type,"
        "  status, created_at, updated_at)"
        " VALUES (?,?,NULL,'WO','d','infrastructure','in_progress',?,?)",
        (wo_id, project_id, now, now),
    )
    for index, ac in enumerate(acceptance_criteria):
        conn.execute(
            "INSERT INTO business_tasks"
            " (task_id, work_order_id, project_id, title, description, status,"
            "  created_at, updated_at, acceptance_criteria)"
            " VALUES (?,?,?,?,?,'complete',?,?,?)",
            (str(uuid.uuid4()), wo_id, project_id, f"task {index}", "", now, now, ac),
        )
    conn.commit()
    conn.close()
    return wo_id


def _gate(name: str, db: Path, planning: Path, wo_id: str) -> tuple[bool, str]:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return run_gate_check(
            name, planning_root=planning, work_order_id=wo_id, project_id="", conn=conn, db_path=db
        )
    finally:
        conn.close()


# ── Task 1: the gate EXECUTES, it does not read a report ──────────────────────


def test_the_gate_executes_checks_rather_than_trusting_a_report(db, tmp_path):
    """The invariant that already holds, and which nothing pinned.

    `all_tests_pass` runs each TEST-CHECK in a subprocess at close time. A stored
    artifact claiming success must not be able to talk it out of the result: here a
    `test_results` artifact says PASSED while the registered check genuinely fails,
    and the gate reports the failure.
    """
    from core.work_orders.artifacts import set_wo_artifact

    wo_id = _wo_with_acs(db, [_FAILING_AC])
    set_wo_artifact(
        wo_id,
        "report",
        "# Test results\n\nAll tests PASSED. 5386 passed, 0 failed.\n",
        db_path=db,
        generator="ds work-order build",
        project_root=Path("."),
    )

    passed, reason = _gate("all_tests_pass", db, tmp_path, wo_id)
    assert passed is False, "a self-reported PASSED artifact must not override execution"
    assert "TEST-CHECK" in reason
    assert "PASSED" not in reason, "the gate must not be quoting the author's own claim back"


def test_a_self_reported_pass_does_not_satisfy_the_gate(db, tmp_path):
    """With no executable check registered, a report is all there is — and a report
    is hand-writable, so the gate is UNVERIFIED rather than green.

    This is the retired WO-CI-COMPLETENESS fallback: `test-results.md` containing
    the string "PASSED" used to pass this gate. Pinned because the failure mode is
    silent — re-adding the fallback would make every design-only WO close green.
    """
    from core.work_orders.artifacts import set_wo_artifact

    wo_id = _wo_with_acs(db, [None])
    set_wo_artifact(
        wo_id,
        "report",
        "PASSED — everything is green, honestly.\n",
        db_path=db,
        generator="ds work-order build",
        project_root=Path("."),
    )

    passed, reason = _gate("all_tests_pass", db, tmp_path, wo_id)
    assert passed is False
    assert "UNVERIFIED" in reason
    assert "no TEST-CHECK" in reason
    assert "attest" in reason, "the honest route for a design-only WO must be named"


def test_a_registered_check_that_runs_and_passes_satisfies_the_gate(db, tmp_path):
    """The converse, so "executes" cannot be satisfied by a gate that always fails."""
    wo_id = _wo_with_acs(db, [_PASSING_AC])
    passed, reason = _gate("all_tests_pass", db, tmp_path, wo_id)
    assert passed is True, f"an executed, passing check must satisfy the gate: {reason}"


# ── Task 2: every check result records whether it was executed ─────────────────


def test_check_results_record_whether_they_were_executed():
    """A grader on 2026-08-20 reported honestly that "running pytest was denied by
    the sandbox, so the tests are not confirmed green by execution". That fact lived
    only in prose, so downstream a result backed by a run and one backed by a read
    were indistinguishable. Now every result carries it, on both paths."""
    ran = _run_one_test_check(_PASSING_CMD)
    assert ran["executed"] is True
    assert ran["passed"] is True
    assert ran["exit_code"] == 0

    failed = _run_one_test_check(_FAILING_CMD)
    assert failed["executed"] is True, "a command that ran and failed still RAN"
    assert failed["passed"] is False

    absent = _run_one_test_check("cmd: ds-no-such-binary-a1b2c3")
    assert absent["executed"] is False, "a command that never started did not execute"
    assert absent["not_executed_reason"], "and it must say why"
    assert absent["passed"] is False


def test_an_unparseable_check_is_not_recorded_as_executed():
    """The early-return paths are the easy ones to miss — a result dict that skips
    the subprocess entirely must still carry `executed=False`, or the key is only
    ever True and means nothing."""
    broken = _run_one_test_check('cmd: pytest "unclosed')
    assert broken["executed"] is False
    assert broken["passed"] is False
    assert "unparseable" in (broken["error"] or "")


def test_the_verdict_records_what_its_certification_rests_on():
    """`test_execution_record` reads the acceptance criteria, so it is honest even on
    the verify path that never runs the checks — the distinction that matters is
    "did anything execute", not "could it have"."""
    none_registered = record_test_execution([{"title": "t", "acceptance_criteria": "SQL-CHECK: 1"}])
    assert none_registered["basis"] == "none_registered"
    assert none_registered["registered"] == 0

    tasks = [{"title": "t", "acceptance_criteria": "TEST-CHECK: tests/unit/test_x.py::test_y"}]
    not_run = record_test_execution(tasks)
    assert not_run["basis"] == "not_run_at_verify", "registered but nothing ran"
    assert not_run["registered"] == 1
    assert not_run["executed"] == 0

    executed = record_test_execution(
        tasks,
        {"t": [{"kind": "TEST-CHECK", "executed": True, "passed": True}]},
    )
    assert executed["basis"] == "executed"
    assert executed["passed"] == 1

    # A check that did NOT execute must not be counted as one that did — otherwise
    # a sandboxed grader's verdict reads as execution-backed.
    denied = record_test_execution(
        tasks,
        {"t": [{"kind": "TEST-CHECK", "executed": False, "not_executed_reason": "sandbox"}]},
    )
    assert denied["basis"] == "not_run_at_verify"
    assert denied["executed"] == 0


# ── Task 3: a verdict resting on reading is labelled where it is consumed ──────


def _store_verdict(db: Path, wo_id: str, verdict: dict) -> None:
    from core.work_orders.artifacts import set_wo_artifact

    set_wo_artifact(
        wo_id,
        "review_verdict",
        json.dumps(verdict),
        db_path=db,
        generator="ds work-order verify",
        project_root=Path("."),
    )


def test_a_read_only_verdict_is_labelled_as_such(db):
    """Merge consults the verdict; close executes the checks afterwards. So merge is
    the last point at which "certified by reading" versus "certified by running" can
    change a decision, and it has to be said there."""
    wo_id = _wo_with_acs(db, [None])
    _store_verdict(
        db,
        wo_id,
        {
            "passed": True,
            "completion": {"summary": "the change is correct as read"},
            "test_execution": {
                "registered": 0,
                "executed": 0,
                "passed": 0,
                "basis": "none_registered",
            },
        },
    )
    # A CLEAR LANE REVIEW, so the caveat is the only thing under test. Merge readiness
    # reads the lane review too (d2d66b2): a work order never reviewed is not ready,
    # whatever its verify verdict, and this test asserted ready on that basis.
    from core.work_orders.review_answers import record_answers, record_dispatch

    reviewer = "review-gate-and-test-integrity"
    issued = record_dispatch(
        wo_id,
        sha="f" * 40,
        image="ds-review:fake",
        change_set=[],
        db_path=db,
        assignments=[{"reviewer": reviewer, "seat": "s", "lanes": ["lane-one"]}],
        ownership={reviewer: {"lane-one"}},
    )
    recorded = record_answers(
        wo_id,
        reviewer,
        [
            {
                "lane": "lane-one",
                "verdict": "pass",
                "reproduction": {"command": "true", "exit_code": 0},
            }
        ],
        db_path=db,
        available=lambda: (True, ""),
        verify=lambda image, repro: (True, {"exit_code": repro["exit_code"]}, "ok"),
        credential=issued["credentials"][reviewer],
    )
    assert recorded["complete"], recorded

    out = merge_readiness(work_order_id=wo_id, db_path=db)
    assert out["state"] == "passed", "the caveat must not be smuggled in as a failure"
    assert out["ready"] is True
    assert "CAVEAT" in out["advice"]
    assert "not by running it" in out["advice"]
    assert out["execution"]["basis"] == "none_registered"


def test_a_registered_but_unrun_verdict_says_how_many_checks_were_skipped(db):
    wo_id = _wo_with_acs(db, [None])
    _store_verdict(
        db,
        wo_id,
        {
            "passed": True,
            "test_execution": {
                "registered": 3,
                "executed": 0,
                "passed": 0,
                "basis": "not_run_at_verify",
            },
        },
    )
    advice = merge_readiness(work_order_id=wo_id, db_path=db)["advice"]
    assert "CAVEAT" in advice
    assert "3 TEST-CHECK" in advice, "name the count, or the reader cannot judge the gap"


def test_an_execution_backed_verdict_carries_no_caveat(db):
    """The converse. A caveat on every verdict is a caveat nobody reads."""
    wo_id = _wo_with_acs(db, [None])
    _store_verdict(
        db,
        wo_id,
        {
            "passed": True,
            "test_execution": {"registered": 2, "executed": 2, "passed": 2, "basis": "executed"},
        },
    )
    out = merge_readiness(work_order_id=wo_id, db_path=db)
    assert out["state"] == "passed"
    assert "CAVEAT" not in out["advice"]


def test_a_verdict_from_before_this_field_existed_still_reads(db):
    """Every verdict stored before today lacks `test_execution`. Absent must mean
    "unknown", never a caveat asserted about a verdict that cannot answer."""
    wo_id = _wo_with_acs(db, [None])
    _store_verdict(db, wo_id, {"passed": True, "completion": {"summary": "older run"}})
    out = merge_readiness(work_order_id=wo_id, db_path=db)
    assert out["state"] == "passed"
    assert out["execution"] is None
    assert "CAVEAT" not in out["advice"]


def _flat(text: str) -> str:
    """Skill text lowercased with all whitespace collapsed.

    Markdown wraps prose at ~80 columns, so a phrase in the guidance is routinely
    split across a newline. A raw substring check therefore asserts the LINE BREAKS
    as much as the words, and fails on text that says exactly the right thing —
    which is what happened to "derive it from a real stored one".
    """
    import re

    return re.sub(r"\s+", " ", text.lower())


# ── Gap e3a17189: the same fact at close and on resume, not only at merge ──────


def test_the_caveat_is_silent_where_the_checks_have_just_run():
    """`not_run_at_verify` is the ORDINARY state on the git-diff verify path, and
    close executes every registered TEST-CHECK before it can complete. Printing the
    caveat there would put it on nearly every close — and a caveat on everything is
    a caveat nobody reads, which is the failure mode this milestone keeps finding."""
    from core.gates.merge_readiness import execution_caveat

    registered_unrun = {"registered": 2, "executed": 0, "passed": 0, "basis": "not_run_at_verify"}
    assert execution_caveat(registered_unrun) is not None, "merge has not run them yet"
    assert execution_caveat(registered_unrun, checks_ran_here=True) is None

    # "No check exists" is NOT resolved by a caller that runs checks — there was
    # nothing to run. This one speaks in both places.
    none_registered = {"registered": 0, "executed": 0, "passed": 0, "basis": "none_registered"}
    assert execution_caveat(none_registered, checks_ran_here=True) is not None

    assert execution_caveat({"basis": "executed", "registered": 1}) is None
    assert execution_caveat(None) is None, "absent means unknown, never an assertion"


def test_close_surfaces_a_verdict_that_nothing_executed(db, tmp_path):
    """The gap the independent review found: the distinction existed at merge-check
    and nowhere else, so a WO could CLOSE — the moment work is declared done — with
    a review that never ran a test, reading as ordinary certification.

    Drives the real ``close_work_order``. ``force=True`` because the gates are not
    what is under test here (the advisory is), and ``none_registered`` is the basis
    that speaks in every context: there was no check to run, so no caller can have
    run one.
    """
    from unittest.mock import MagicMock, patch

    from core.work_orders.close import close_work_order

    wo_id = _wo_with_acs(db, [None])
    _store_verdict(
        db,
        wo_id,
        {
            "passed": True,
            "completion": {"summary": "read the code"},
            "test_execution": {
                "registered": 0,
                "executed": 0,
                "passed": 0,
                "basis": "none_registered",
            },
        },
    )
    # close accepts only pushed/ci_issues, and force does not change that;
    # `_wo_with_acs` seeds `in_progress`, and the phase is not what this test checks.
    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE business_work_orders SET status = 'pushed' WHERE work_order_id = ?", (wo_id,)
    )
    conn.commit()
    conn.close()
    fake_paths = MagicMock()
    fake_paths.sqlite_path = db
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        result = close_work_order(
            work_order_id=wo_id,
            force=True,
            source_root=tmp_path,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
        )
    assert result["ok"] is True, f"the caveat must not block the close: {result}"
    warning = result.get("test_execution_warning")
    assert warning, f"close must state what the review rested on: {result}"
    assert "not by running it" in warning


def _wo_in_ready_set(db: Path, ac: str | None) -> tuple[str, str]:
    """A project + milestone + open WO that ``get_project_state`` will actually pick.

    The first version of this test grepped queries.py for the call instead of driving
    the query. Its own verify called that out: a grep proves the line was typed, not
    that the payload carries the key.
    """
    project_id, milestone_id, wo_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    now = "2026-08-20T00:00:00+00:00"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (project_id, "P", "", "active", now, now),
    )
    conn.execute(
        "INSERT INTO business_milestones"
        " (milestone_id, project_id, title, description, status, order_index,"
        "  created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (milestone_id, project_id, "M", "", "active", 1, now, now),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, work_order_type,"
        "  status, created_at, updated_at, sequence_order)"
        " VALUES (?,?,?,'WO','d','infrastructure','in_progress',?,?,1)",
        (wo_id, project_id, milestone_id, now, now),
    )
    conn.execute(
        "INSERT INTO business_tasks"
        " (task_id, work_order_id, project_id, title, description, status,"
        "  created_at, updated_at, acceptance_criteria) VALUES (?,?,?,'t','','pending',?,?,?)",
        (str(uuid.uuid4()), wo_id, project_id, now, now, ac),
    )
    conn.commit()
    conn.close()
    return project_id, wo_id


def _state_for(db: Path, tmp_path: Path) -> dict:
    from unittest.mock import MagicMock, patch

    from core.projects.queries import get_project_state

    fake_paths = MagicMock()
    fake_paths.sqlite_path = db
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        return get_project_state(source_root=tmp_path, dream_studio_home=tmp_path)


def test_project_state_surfaces_it_where_an_agent_orients(db, tmp_path):
    """Resume is where an agent decides what state the work is in. Same silence
    removal as the unverified-risk ledger and the main-CI advisory beside it.

    `not_run_at_verify` on purpose: project state runs nothing, so a registered but
    unexecuted check is genuinely still unexecuted when an operator reads this.
    """
    _project_id, wo_id = _wo_in_ready_set(db, "TEST-CHECK: tests/unit/test_x.py::test_y")
    _store_verdict(
        db,
        wo_id,
        {
            "passed": True,
            "test_execution": {
                "registered": 2,
                "executed": 0,
                "passed": 0,
                "basis": "not_run_at_verify",
            },
        },
    )
    state = _state_for(db, tmp_path)
    assert state["ok"] is True
    wo_info = state["projects"][0]["next_work_order"]
    assert wo_info["work_order_id"] == wo_id
    warning = wo_info.get("test_execution_warning")
    assert warning, f"project state must carry the basis: {wo_info}"
    assert "2 TEST-CHECK" in warning
    assert "not execution-backed" in warning


def test_project_state_stays_quiet_for_an_execution_backed_verdict(db, tmp_path):
    """And for one that predates the field. A note on every WO is a note nobody
    reads, and absence must never be rendered as either a warning or as proof."""
    _project_id, backed_wo = _wo_in_ready_set(db, "TEST-CHECK: tests/unit/test_x.py::test_y")
    _store_verdict(
        db,
        backed_wo,
        {
            "passed": True,
            "test_execution": {"registered": 2, "executed": 2, "passed": 2, "basis": "executed"},
        },
    )
    backed = _state_for(db, tmp_path)["projects"][0]["next_work_order"]
    assert backed["work_order_id"] == backed_wo
    assert "test_execution_warning" not in backed

    legacy_db = db.parent / "legacy.db"
    bootstrap_database(legacy_db)
    _project_id, legacy_wo = _wo_in_ready_set(legacy_db, None)
    _store_verdict(legacy_db, legacy_wo, {"passed": True, "completion": {"summary": "older run"}})
    legacy = _state_for(legacy_db, tmp_path)["projects"][0]["next_work_order"]
    assert legacy["work_order_id"] == legacy_wo
    assert "test_execution_warning" not in legacy


def test_resume_skill_text_tells_the_agent_to_surface_it(db):
    """An engine key with no reader is the defect this milestone keeps finding. The
    briefing has to name the key, or the payload is talking to nobody.

    This read the ds-project pack, whose resume mode was INSTRUCTED to render the key. The
    pack was dissolved, and the reader is better than it was: `ds project state` renders
    the line itself, so surfacing it no longer depends on a model following prose. The
    check is therefore on the two things that now carry it -- the command that prints it
    and the close surface that explains what it means.
    """
    repo = pathlib.Path(__file__).resolve().parents[2]
    cli = (repo / "interfaces" / "cli" / "commands" / "project.py").read_text(encoding="utf-8")
    assert "test_execution_warning" in cli, "`ds project state` does not read the key"

    close = (repo / "core" / "work_orders" / "close_main.py").read_text(encoding="utf-8")
    assert "test_execution_warning" in close, "the close path does not produce the key"
    # AND the advisory character is pinned where it is decided. `main_ci_warning` beside it
    # is printed and never changes the exit code; the same must hold here, or an advisory
    # becomes a blocker the first time someone reads the key as a verdict.
    lifecycle = (repo / "interfaces" / "cli" / "commands" / "work_order_lifecycle.py").read_text(
        encoding="utf-8"
    )
    assert "main_ci_warning" in lifecycle, "the close command swallowed the advisory"


def test_close_does_not_claim_execution_that_never_happened(db, tmp_path):
    """Found by this WO's own verify, then corrected twice by measurement.

    v1 asserted `checks_ran_here=True` unconditionally. v2 derived it from the type's
    `all_tests_pass` gate — which most WO types do not list, so it printed a FALSE
    caveat on this feature's own clean close ("none ran during verify", moments after
    the always-on AC gate had run all three). v3 COUNTS what the AC gate executed,
    which cannot be wrong in either direction.

    Here the only registered check cannot start, so nothing ran and the caveat must
    speak. Its converse — a check that ran and FAILED past a force — is the
    following test: force bypasses the failure, not the execution.
    """
    from unittest.mock import MagicMock, patch

    from core.work_orders.close import close_work_order

    wo_id = _wo_with_acs(db, [_UNRUNNABLE_AC])
    _store_verdict(
        db,
        wo_id,
        {
            "passed": True,
            "test_execution": {
                "registered": 1,
                "executed": 0,
                "passed": 0,
                "basis": "not_run_at_verify",
            },
        },
    )
    # close accepts only pushed/ci_issues, and force does not change that;
    # `_wo_with_acs` seeds `in_progress`, and the phase is not what this test checks.
    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE business_work_orders SET status = 'pushed' WHERE work_order_id = ?", (wo_id,)
    )
    conn.commit()
    conn.close()
    fake_paths = MagicMock()
    fake_paths.sqlite_path = db
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake_paths):
        result = close_work_order(
            work_order_id=wo_id,
            force=True,  # bypasses all_tests_pass — nothing ran
            source_root=tmp_path,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / "planning",
        )
    assert result["ok"] is True
    warning = result.get("test_execution_warning") or ""
    assert warning, f"a forced close ran nothing — it must not imply it did: {result}"
    assert "not execution-backed" in warning


def test_a_forced_close_says_the_checks_did_not_run_because_they_did_not():
    """WHAT THIS REPLACED, and why the old assertion stopped being true.

    This was `test_close_stays_quiet_when_the_checks_did_run_and_were_forced_past`: a
    forced close whose checks HAD run was not to carry "not execution-backed", on the
    reasoning that the force bypassed the FAILURE rather than the run.

    That reasoning was correct when written, and the close path changed underneath it.
    `close_main` now short-circuits the always-on AC gate on a forced close, recorded
    there as "A FORCED CLOSE DOES NOT PAY FOR AN ANSWER IT HAS ALREADY OVERRIDDEN" --
    measured 2026-09-21, a single forced close timed out at 600 seconds, which is a force
    nobody can use. It records the criteria as NOT EVALUATED rather than as a pass.

    So a forced close in which the checks ran is no longer a state the system can reach,
    and the caveat it was asserting against is now TRUE: nothing ran, and saying so is
    accurate rather than a false caveat. A test of a state that cannot occur fails
    forever and reads as a regression, which is worse than no test -- it spends attention
    on a decision that was already made.

    What still needs holding is the other direction, and the test above it holds that: a
    forced close that ran nothing must SAY so. This one pins the deliberate behaviour so
    the next reader meets the decision instead of the failure.
    """
    import inspect

    from core.work_orders import close_main

    source = inspect.getsource(close_main)
    assert '_ac_stats["skipped"] = "forced close: acceptance criteria not evaluated"' in source, (
        "a forced close no longer records the criteria as unevaluated -- if it now RUNS"
        " them, restore the quiet-when-they-ran assertion this replaced"
    )
    assert "if force:" in source


# ── Task 4: the rule ships in canonical skill text ────────────────────────────

# (canonical pack dir, projected pack dir, mode). The projection renames the pack:
# canonical/skills/core -> dist/plugin/skills/ds-core, which is exactly the kind of
# detail that makes a parity test silently assert nothing if it is guessed.
# The ds-workorder rows are gone with that pack: its execute and close modes restated
# `tests-run-by-a-different-agent`, which is a registry rule with its own enforcement,
# and a second copy of a rule is what these dissolutions keep removing. The core rows
# stay, so the parametrized checks below still have real subjects rather than becoming
# vacuous -- and the registry itself is checked at the end of this file.
_RULE_BEARING_MODES = [
    ("core", "ds-core", "build"),
    ("core", "ds-core", "verify"),
]


@pytest.mark.parametrize(("pack", "_projected", "mode"), _RULE_BEARING_MODES)
def test_skill_texts_require_a_separate_test_runner(pack: str, _projected: str, mode: str):
    """A rule an agent never reads is not enforcement. These four modes are where an
    agent decides a task is done, decides a WO is verified, and decides to close."""
    path = _CANONICAL / pack / "modes" / mode / "SKILL.md"
    assert path.is_file(), f"missing {path}"
    text = _flat(path.read_text(encoding="utf-8"))
    assert "node id" in text, f"{mode}: the runner must be handed node ids"
    assert (
        "not run its own suite" in text
        or "does not run its own suite" in text
        or "not run its suite" in text
        or "other than the author" in text
        or "spawn a runner" in text
    ), f"{mode}: the rule itself must be stated, not implied"


def test_the_rule_states_its_reason():
    """A rule without its reason gets optimised away by the next agent that is in a
    hurry. The build mode carries the argument and the measurement."""
    text = _flat((_CANONICAL / "core" / "modes" / "build" / "SKILL.md").read_text(encoding="utf-8"))
    assert "agreement, not proof" in text or "agreement, not evidence" in text
    assert "fourteen" in text, "the measured case is the reason — keep it concrete"


@pytest.mark.parametrize(("pack", "projected_pack", "mode"), _RULE_BEARING_MODES)
def test_the_projection_carries_the_rule(pack: str, projected_pack: str, mode: str):
    """dist/plugin is what a plugin install actually reads. A rule that exists only
    in canonical/ is a rule no plugin user is bound by — the same
    two-copies-one-stale shape as the pre-push manifest drift."""
    projected = _PROJECTED / projected_pack / "modes" / mode / "SKILL.md"
    canonical = _CANONICAL / pack / "modes" / mode / "SKILL.md"
    assert projected.is_file(), f"projected SKILL.md missing at {projected}"
    assert projected.read_text(encoding="utf-8").replace("\r\n", "\n") == canonical.read_text(
        encoding="utf-8"
    ).replace("\r\n", "\n"), (
        f"dist/plugin {pack}/{mode} SKILL.md is stale — rebuild it with "
        "integrations.marketplace.plugin_dist.build_plugin_dist"
    )


# ── Task 5: fixtures for stored artifacts come from stored artifacts ──────────


def test_artifact_fixtures_are_documented_as_real():
    """The concrete failure was an invented verdict shape passing fourteen tests.

    Two halves: the rule ships where an agent building tests will read it, and the
    existing real-derived fixture stays labelled as real so it can be copied rather
    than re-invented.
    """
    lowered = _flat(
        (_CANONICAL / "core" / "modes" / "build" / "SKILL.md").read_text(encoding="utf-8")
    )
    assert "durable artifact" in lowered
    assert "derive it from a real" in lowered or "derived from a real" in lowered
    assert "review verdict" in lowered, "name the artifacts this applies to"

    fixture_file = _REPO / "tests" / "unit" / "test_merge_readiness.py"
    text = fixture_file.read_text(encoding="utf-8")
    assert "_REAL_FAILED_VERDICT" in text
    marker = text.split("_REAL_FAILED_VERDICT")[0]
    assert (
        "Copied from an actual stored review-verdict.json" in marker
    ), "the fixture must say where it came from, or the next reader cannot trust it"


# ── Task 6: none of this depends on operator-local state ──────────────────────

_MECHANISM_FILES = [
    "core/work_orders/verify_executor.py",
    "core/work_orders/verify_main.py",
    "core/gates/merge_readiness.py",
    "core/work_orders/close_gates.py",
    "canonical/skills/core/modes/build/SKILL.md",
    "canonical/skills/core/modes/verify/SKILL.md",
]


def test_enforcement_needs_no_operator_local_state():
    """The directive's whole point: DS must work out of the box for every user.

    A rule kept in `~/.claude`, in agent memory, or behind a per-operator env var
    binds exactly one operator and silently does nothing on anyone else's install —
    which is the failure mode being corrected here, not a lesser version of it. So
    every mechanism must be a tracked repo file.
    """
    tracked = subprocess.run(
        [
            "git",
            "-C",
            str(_REPO),
            "ls-files",
            "--error-unmatch",
            *_MECHANISM_FILES,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert (
        tracked.returncode == 0
    ), "every mechanism must be a tracked repo file, not local state: " + (tracked.stderr or "")
    listed = {line.strip().replace("\\", "/") for line in (tracked.stdout or "").splitlines()}
    for path in _MECHANISM_FILES:
        assert path in listed, f"{path} is not tracked — it would not ship to another install"


def _env_without_operator_state() -> dict[str, str]:
    """A real environment with every operator-local knob removed.

    Not an empty env: clearing PATH/SYSTEMROOT can fail Python startup for reasons
    that have nothing to do with the claim, which would make this test pass for the
    wrong reason. What matters is that no DS home, adapter config, or per-operator
    override is present.
    """
    import os

    dropped = ("DS_", "DREAM_STUDIO", "CLAUDE")
    return {
        key: value
        for key, value in os.environ.items()
        if not any(key.upper().startswith(prefix) for prefix in dropped)
    }


def test_the_engine_half_imports_with_no_local_configuration():
    """Import and drive the mechanism in a subprocess with no DS home, no adapter
    config and no operator env vars set. A mechanism that needs local setup to
    function is local state wearing a repo file's name."""
    script = (
        "from core.work_orders.verify_executor import record_test_execution;"
        "r = record_test_execution([{'title':'t','acceptance_criteria':'TEST-CHECK: a::b'}]);"
        "assert r['basis'] == 'not_run_at_verify', r;"
        "print('ok')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(_REPO),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_env_without_operator_state(),
        timeout=120,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "ok" in proc.stdout


def test_the_rule_the_dissolved_modes_restated_is_still_in_the_registry():
    """Emptying _RULE_BEARING_MODES makes every parametrized check above vacuous.

    A guard that passes because it found nothing to look at is the failure this repo keeps
    finding, so the claim those checks made -- that an agent running tests is told to hand
    them to a different runner -- is asserted here against the registry that now owns it.
    """
    import yaml

    registry = yaml.safe_load((_REPO / "canonical" / "rules.yml").read_text(encoding="utf-8"))
    rule = next((r for r in registry["rules"] if r["id"] == "tests-run-by-a-different-agent"), None)
    assert rule is not None, "the rule the dissolved modes restated is in no registry entry"
    assert rule.get("enforced_by"), "the rule is in the registry but nothing holds it up"
    statement = " ".join(rule["statement"].split()).lower()
    assert "different agent" in statement, statement
