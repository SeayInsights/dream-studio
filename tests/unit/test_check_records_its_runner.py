"""Every check result records WHO ran it, and the gates refuse a runner that wrote the work.

Operator directive: tests and evals are always run by a different agent than the one that
authored them, ENFORCED in the harness. Three pieces, all pinned here:

1. every check result records its runner, including the harness-assigned run id;
2. every authority write that starts, completes or closes a task or work order stamps the run
   that made it (``trace.author_run``), or ``unknown`` when no launched run made it;
3. the close and verify gates compare the two and refuse -- through the real close path -- when
   the runner is an author (or was launched by one), when the runner is unknown, or when the
   author is unknown. The only way past is the operator's own ``close --force``.

WHAT IS NOT ENFORCED, and is named in the rule's ``residual_risk`` rather than left to a reader to
notice: a mutation made outside any launched run is attributed to no one (it refuses, it is not
traced), a program running as the same user can set its own run id, and commits are not
attributed to runs.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from pathlib import Path

import pytest

from core.verified_runs.run_id import RUN_ID_ENV, new_run_id
from core.work_orders.verify_executor import _runner_identity
from tests.helpers.authority_home import (
    authority_home,
    close as _close,
    do_the_work as _do_the_work,
    refusals as _refusals,
    seed_work_order as _seed_work_order,
    spooled as _spooled,
    status as _status,
)


def test_the_identity_names_the_session_the_adapter_the_host_and_the_process():
    identity = _runner_identity()
    assert set(identity) == {"run", "session", "adapter", "host", "pid"}
    assert all(isinstance(v, str) and v for v in identity.values())


def test_an_absent_session_is_recorded_as_unknown_not_omitted(monkeypatch):
    """An absent field reads as "nobody asked"; an explicit unknown reads as "asked, and
    the answer was not available". Every other honesty fix in this module turns on that
    distinction, and a runner field that vanished when the environment was bare would make
    a CI run and an author run look identical again."""
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("DS_ADAPTER_ID", raising=False)

    identity = _runner_identity()
    assert identity["session"] == "unknown"
    assert identity["adapter"] == "unknown"


def test_a_present_session_is_captured(monkeypatch):
    monkeypatch.setenv("CLAUDE_SESSION_ID", "sess-abc-123")
    monkeypatch.setenv("DS_ADAPTER_ID", "claude")

    identity = _runner_identity()
    assert identity["session"] == "sess-abc-123"
    assert identity["adapter"] == "claude"


def test_two_processes_are_distinguishable():
    """The pid is what separates two runs on one host when neither carries a session."""
    import os

    assert _runner_identity()["pid"] == str(os.getpid())


def test_every_check_result_carries_a_runner(tmp_path):
    """Driven through the real runner, so the field cannot silently stop being attached.

    A TEST-CHECK naming a node that does not exist still produces a RESULT -- misaddressed
    is not failed -- and that result must carry a runner too, otherwise the identity would
    be present only on the happy path.
    """
    from core.work_orders.verify_executor import run_executable_checks

    tasks = [
        {
            "task_id": "t1",
            "title": "a check that cannot resolve",
            "acceptance_criteria": "TEST-CHECK: tests/unit/test_does_not_exist.py::test_nope",
        }
    ]
    # The return is `task_title -> [check, ...]`, not a flat list. Read from the signature
    # rather than assumed: assuming a shape is how the previous verdict-shape defect got in.
    results = run_executable_checks(tasks, tmp_path / "studio.db")
    assert results, "the runner returned no results at all"
    checks = [c for per_task in results.values() for c in per_task]
    assert checks, f"no check results under any task: {results}"
    for check in checks:
        assert "runner" in check, f"a check result carries no runner: {check}"
        assert check["runner"].get("session"), "the runner records no session field"
        assert check["runner"].get("run"), "the runner records no run id (unknown, at worst)"
        assert "executed" in check, "the pre-existing executed field must survive"


# ---------------------------------------------------------------------------------------------
# The comparison, through the real mutation and close paths in a temp home.
# ---------------------------------------------------------------------------------------------


@pytest.fixture
def authority(tmp_path, monkeypatch):
    yield from authority_home(tmp_path, monkeypatch)


def test_a_check_run_by_an_author_of_the_work_order_is_refused_at_close(authority, monkeypatch):
    """The rule, end to end through the real mutations and the real close.

    Run A starts and completes the work order's tasks. A closing it means A ran the checks that
    certify its own work: refused. A verifier launched BY A is still A's: refused, so an author
    cannot launder its run into an independent one. Run B, launched separately, passes.
    """
    home, db = authority
    wo, tasks = _seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-author")
    _do_the_work(home, wo, tasks)

    refused = _refusals(_close(home, wo))
    assert "is an author of this work order" in refused, refused
    assert "r-author" in refused
    assert _status(db, wo) == "pushed", "a refused close must leave the work order where it was"

    monkeypatch.setenv(RUN_ID_ENV, new_run_id(parent="r-author"))
    assert "is an author" in _refusals(_close(home, wo)), "a child of the author is the author"

    monkeypatch.setenv(RUN_ID_ENV, "r-verifier")
    closed = _close(home, wo)
    assert closed["ok"] is True, f"an independent launched runner must be able to close: {closed}"
    assert _status(db, wo) == "closed"


def test_a_check_run_outside_any_launched_run_is_refused_naming_the_runner(authority, monkeypatch):
    home, db = authority
    wo, tasks = _seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-author")
    _do_the_work(home, wo, tasks)

    monkeypatch.delenv(RUN_ID_ENV)
    refused = _refusals(_close(home, wo))
    assert "RUNNER is unknown" in refused, refused
    assert f"ds work-order verify-run {wo}" in refused, "the refusal must say how to fix it"
    assert "AUTHOR is unknown" not in refused, "the author side is known and must not be blamed"


def test_work_done_outside_any_launched_run_has_an_unknown_author_and_is_refused(
    authority, monkeypatch
):
    home, db = authority
    wo, tasks = _seed_work_order(db, home)
    _do_the_work(home, wo, tasks)  # no run id: the terminal, or anything the harness did not launch

    for event_type in ("task.started", "task.completed"):
        stamps = [e["trace"].get("author_run") for e in _spooled(home, event_type)]
        assert stamps == ["unknown"] * len(
            tasks
        ), f"{event_type} must record author 'unknown' explicitly, never omit it: {stamps}"

    monkeypatch.setenv(RUN_ID_ENV, "r-verifier")
    refused = _refusals(_close(home, wo))
    assert "AUTHOR is unknown" in refused, refused
    assert "RUNNER is unknown" not in refused, "the runner is a launched run and known"
    assert _status(db, wo) == "pushed"


def test_an_independent_launched_runner_passes_and_the_close_is_stamped(authority, monkeypatch):
    home, db = authority
    wo, tasks = _seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-author/build")
    _do_the_work(home, wo, tasks)

    # A sibling under the same orchestrator, not a descendant of the author.
    monkeypatch.setenv(RUN_ID_ENV, "r-author/verify")
    closed = _close(home, wo)
    assert closed["ok"] is True, closed

    [event] = _spooled(home, "work_order.closed")
    assert event["trace"]["author_run"] == "r-author/verify"
    assert {e["trace"]["author_run"] for e in _spooled(home, "task.completed")} == {
        "r-author/build"
    }


def test_the_operator_override_is_the_only_way_past_and_is_recorded(authority, monkeypatch):
    """No argument an agent can pass skips the comparison; ``--force`` (which the CLI makes the
    owner answer for) and the operator's own message close are the existing overrides."""
    home, db = authority
    wo, tasks = _seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-author")
    _do_the_work(home, wo, tasks)

    _refusals(_close(home, wo, skip_verify=True))
    forced = _close(home, wo, force=True)
    assert forced["ok"] is True and forced["forced"] is True
    [event] = _spooled(home, "work_order.closed")
    assert event["payload"]["forced"] is True and event["trace"]["author_run"] == "r-author"


def test_the_all_tests_pass_gate_applies_the_same_rule(authority, monkeypatch):
    from core.work_orders.close_gates import run_gate_check
    from tests.helpers.independent_runner import record_authors

    home, db = authority
    wo, _tasks = _seed_work_order(db, home)
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE business_tasks SET status = 'complete' WHERE work_order_id = ?", (wo,))
    conn.commit()
    conn.row_factory = sqlite3.Row

    def gate() -> tuple[bool, str]:
        return run_gate_check(
            "all_tests_pass",
            planning_root=home / "planning",
            work_order_id=wo,
            project_id="",
            conn=conn,
            db_path=db,
        )

    record_authors(db, wo, author="r-author")
    monkeypatch.setenv(RUN_ID_ENV, "r-author")
    passed, reason = gate()
    assert passed is False and "is an author of this work order" in reason, reason
    monkeypatch.delenv(RUN_ID_ENV)
    passed, reason = gate()
    assert passed is False and "RUNNER is unknown" in reason, reason
    monkeypatch.setenv(RUN_ID_ENV, "r-verifier")
    passed, reason = gate()
    assert passed is True, reason

    conn.execute("DELETE FROM business_canonical_events WHERE work_order_id = ?", (wo,))
    conn.commit()
    passed, reason = gate()
    assert passed is False and "AUTHOR is unknown" in reason, reason
    conn.close()


def test_verify_does_not_certify_from_a_check_the_author_ran(authority, monkeypatch):
    """The verify path's authority-evidence layer certifies a work order from its executable
    checks when no commit evidence exists. It must not do so from a check the author ran."""
    import subprocess

    from core.work_orders.verify import verify_work_order
    from tests.helpers.independent_runner import record_authors

    home, db = authority
    repo = home.parent / "repo"
    repo.mkdir()
    for argv in (
        ["init", "-q"],
        ["config", "user.email", "t@t"],
        ["config", "user.name", "t"],
        ["commit", "-q", "--allow-empty", "-m", "chore: unrelated squash commit (#999)"],
    ):
        subprocess.run(["git", *argv], cwd=str(repo), capture_output=True, check=True)
    wo, _tasks = _seed_work_order(db, home)
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE business_tasks SET status = 'complete' WHERE work_order_id = ?", (wo,))
    conn.commit()
    conn.close()
    record_authors(db, wo, author="r-author")
    monkeypatch.setattr("core.work_orders.verify_git._collect_git_commits", lambda *a, **k: None)

    def verify() -> dict:
        return verify_work_order(
            work_order_id=wo,
            source_root=repo,
            dream_studio_home=home,
            planning_root=home / "planning",
        )

    # No canned graders for the author's run: with nothing independent to certify from, the work is
    # unreviewable and never reaches a grader.
    monkeypatch.delenv("DREAM_STUDIO_VERIFY_MOCK", raising=False)
    monkeypatch.setenv(RUN_ID_ENV, "r-author")
    own = verify()
    assert own.get("unreviewable") is True, "the author's own run must not certify the work"
    assert "cannot certify it" in json.dumps(own), own

    monkeypatch.setenv("DREAM_STUDIO_VERIFY_MOCK", "1")
    monkeypatch.setenv(RUN_ID_ENV, "r-verifier")
    independent = verify()
    assert not independent.get("unreviewable"), independent
    assert independent["certification_basis"] == "authority_evidence"


def test_verify_run_launches_a_separate_run_through_the_real_cli(authority, monkeypatch, capsys):
    """``ds work-order verify-run``: the harness door for the runner side."""
    from interfaces.cli.ds import main

    home, db = authority
    wo, tasks = _seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-author")
    _do_the_work(home, wo, tasks)

    # From inside the author's run the verifier is the author's descendant: refused.
    capsys.readouterr()
    assert main(["--home", str(home), "work-order", "verify-run", wo]) == 1
    captured = capsys.readouterr()
    assert "[verifier-run] r-author/" in captured.err
    assert "is an author of this work order" in captured.out
    assert _status(db, wo) == "pushed"
    assert (
        os.environ[RUN_ID_ENV] == "r-author"
    ), "launching a verifier must leave the caller's own run id as it was"

    # Launched from outside any run it is a fresh root run, independent of the author.
    monkeypatch.delenv(RUN_ID_ENV)
    assert main(["--home", str(home), "work-order", "verify-run", wo]) == 0
    captured = capsys.readouterr()
    assert "[verifier-run] r-" in captured.err
    assert _status(db, wo) == "closed"
    [event] = _spooled(home, "work_order.closed")
    assert event["trace"]["author_run"].startswith("r-")
    assert event["trace"]["author_run"] != "r-author"


def test_verify_run_takes_no_argument_that_skips_the_comparison(capsys):
    from interfaces.cli.ds import build_parser

    parser = build_parser()
    for flag in ("--force", "--message", "--skip-verify", "--owner-answer"):
        with pytest.raises(SystemExit):
            parser.parse_args(["work-order", "verify-run", "wo", flag, "x"])


def test_a_work_order_with_no_recorded_task_events_has_an_unknown_author(authority):
    """Absence of a record is not an empty author set: nobody is "no one"."""
    from core.work_orders.run_identity import authors_of

    home, db = authority
    wo, _tasks = _seed_work_order(db, home)
    conn = sqlite3.connect(str(db))
    try:
        authors = authors_of(conn, wo)
    finally:
        conn.close()
    assert authors.unknown_reason and not authors.runs


def test_starting_and_operator_closing_a_work_order_are_stamped_too(authority, monkeypatch):
    """Every authority write that starts or closes a work order names its run, not only the
    task events the author set is derived from."""
    from core.work_orders.start_main import start_work_order

    home, db = authority
    wo, _tasks = _seed_work_order(db, home)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE business_work_orders SET status = 'created', work_order_type = 'infrastructure'"
        " WHERE work_order_id = ?",
        (wo,),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv(RUN_ID_ENV, "r-orchestrator")
    started = start_work_order(
        work_order_id=wo,
        source_root=home,
        dream_studio_home=home,
        planning_root=home / "planning",
        accept_no_brief=True,
        accept_structure="exercising the start event's author stamp only",
    )
    assert started.get("ok") is True, started
    [event] = _spooled(home, "work_order.started")
    assert event["trace"]["author_run"] == "r-orchestrator"

    monkeypatch.delenv(RUN_ID_ENV)
    from core.work_orders.close_grant import grant

    assert grant(
        wo,
        "duplicate",
        "The operator granted this close, by hand.",
        db_path=db,
        granted_by="op",
        via="terminal",
    )["ok"]
    closed = _close(
        home,
        wo,
        operator_message="The operator closed this without graders.",
        reason_kind="duplicate",
    )
    assert closed["ok"] is True, closed
    [event] = _spooled(home, "work_order.closed")
    assert event["trace"]["author_run"] == "unknown", "an unlaunched close is recorded, not omitted"


# ---------------------------------------------------------------------------------------------
# SQL-CHECK: its query is written by whoever added the task, so it is the author's test too.
# ---------------------------------------------------------------------------------------------

_SQL_CHECK = "SQL-CHECK: SELECT 1 WHERE 1 = 1"


def test_a_sql_check_run_by_an_author_is_refused_like_a_test_check(authority, monkeypatch):
    home, db = authority
    wo, tasks = _seed_work_order(db, home, _SQL_CHECK)
    monkeypatch.setenv(RUN_ID_ENV, "r-author")
    _do_the_work(home, wo, tasks)

    refused = _refusals(_close(home, wo))
    assert "is an author of this work order" in refused, refused
    assert _status(db, wo) == "pushed"

    monkeypatch.setenv(RUN_ID_ENV, new_run_id(parent="r-author"))
    assert "is an author" in _refusals(_close(home, wo)), "a child of the author is the author"

    monkeypatch.setenv(RUN_ID_ENV, "r-verifier")
    assert _close(home, wo)["ok"] is True
    assert _status(db, wo) == "closed"


def test_a_sql_check_run_outside_any_launched_run_names_the_runner(authority, monkeypatch):
    home, db = authority
    wo, tasks = _seed_work_order(db, home, _SQL_CHECK)
    monkeypatch.setenv(RUN_ID_ENV, "r-author")
    _do_the_work(home, wo, tasks)

    monkeypatch.delenv(RUN_ID_ENV)
    refused = _refusals(_close(home, wo))
    assert "RUNNER is unknown" in refused and f"verify-run {wo}" in refused, refused
    assert "AUTHOR is unknown" not in refused


def test_a_sql_check_over_work_with_an_unknown_author_is_refused(authority, monkeypatch):
    home, db = authority
    wo, tasks = _seed_work_order(db, home, _SQL_CHECK)
    _do_the_work(home, wo, tasks)  # outside any launched run

    monkeypatch.setenv(RUN_ID_ENV, "r-verifier")
    assert "AUTHOR is unknown" in _refusals(_close(home, wo))


def test_a_failing_sql_check_is_reported_as_failing_not_as_not_independent(authority, monkeypatch):
    """Only a check that passed certifies anything; a failing one already blocks and must say so."""
    home, db = authority
    wo, tasks = _seed_work_order(db, home, "SQL-CHECK: SELECT 1 WHERE 1 = 0")
    monkeypatch.setenv(RUN_ID_ENV, "r-author")
    _do_the_work(home, wo, tasks)
    refused = _refusals(_close(home, wo))
    assert "is an author" not in refused and "RUNNER is unknown" not in refused, refused


# ---------------------------------------------------------------------------------------------
# The author set's edges: each branch pinned by a case that plants it.
# ---------------------------------------------------------------------------------------------


def test_a_done_task_with_no_completion_event_makes_the_author_unknown(authority):
    """Started by a known run and marked done, but nothing recorded who completed it: the set of
    authors is not known to be complete, so no runner can be shown to be someone else."""
    from core.work_orders.run_identity import authors_of

    home, db = authority
    wo, tasks = _seed_work_order(db, home)
    conn = sqlite3.connect(str(db))
    try:
        for task in tasks:
            conn.execute(
                "INSERT INTO business_canonical_events"
                " (event_id, event_type, event_timestamp, trace, payload, work_order_id, task_id)"
                " VALUES (?, 'task.started', '2026-01-01T00:00:00+00:00', ?, '{}', ?, ?)",
                (str(uuid.uuid4()), json.dumps({"author_run": "r-author"}), wo, task),
            )
        conn.commit()
        started_only = authors_of(conn, wo)
        assert started_only.unknown_reason is None, "nothing is done yet, the set is complete"
        conn.execute("UPDATE business_tasks SET status = 'complete' WHERE task_id = ?", (tasks[0],))
        conn.commit()
        authors = authors_of(conn, wo)
    finally:
        conn.close()
    assert authors.runs == frozenset({"r-author"})
    assert "no recorded completion event" in (authors.unknown_reason or ""), authors


def test_a_runner_whose_id_merely_starts_with_an_authors_is_independent(authority, monkeypatch):
    """``r-run10`` is not a descendant of ``r-run1``: lineage is a path prefix, not a string one."""
    from core.verified_runs.run_id import is_same_or_descendant
    from tests.helpers.independent_runner import record_authors

    assert is_same_or_descendant("r-run1", "r-run1")
    assert is_same_or_descendant("r-run1/verify", "r-run1")
    assert not is_same_or_descendant("r-run10", "r-run1")
    assert not is_same_or_descendant("r-run1x/verify", "r-run1")

    home, db = authority
    wo, _tasks = _seed_work_order(db, home)
    record_authors(db, wo, author="r-run1")
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE business_tasks SET status = 'complete' WHERE work_order_id = ?", (wo,))
    conn.commit()
    conn.close()

    monkeypatch.setenv(RUN_ID_ENV, "r-run1/verify")
    assert "is an author" in _refusals(_close(home, wo))
    monkeypatch.setenv(RUN_ID_ENV, "r-run10")
    closed = _close(home, wo)
    assert closed["ok"] is True, closed


def test_the_ci_watcher_does_not_close_a_work_order_with_an_authored_check(authority, monkeypatch):
    """`ds ci` closes a work order whose merge went green, from outside any launched run. That is
    an unknown runner, so for a work order that carries a check it is refused, and the operator
    closes it with verify-run or an override."""
    from interfaces.cli.commands.ci import _act

    home, db = authority
    wo, tasks = _seed_work_order(db, home)
    monkeypatch.setenv(RUN_ID_ENV, "r-author")
    _do_the_work(home, wo, tasks)
    monkeypatch.delenv(RUN_ID_ENV)

    acted = _act(
        {"work_order_id": wo, "status": "pushed", "project_id": "p"},
        status="success",
        verdict={},
        nodes=[],
        unrunnable=[],
        source_root=home,
        dream_studio_home=home,
        dry_run=False,
        remediation=None,
    )

    assert acted["did"] == "close" and acted["ok"] is False
    assert "RUNNER is unknown" in " ".join(acted["failures"])
    assert _status(db, wo) == "pushed"
