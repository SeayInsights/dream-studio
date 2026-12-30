"""The rest of the read-only authority readers, run from a home whose name is not URL-safe.

``test_close_gates.py`` covers the close-gate, queries and structural-invariant readers.
This file covers the others, one test per family: each reader is given a database in a
directory named ``h#sh``, ``p%41`` and ``a%23b`` and must answer from the rows seeded
into it (``tests/helpers/odd_home_authority.py``). Before they opened the database
through an escaped URI, a ``#`` made them read a different, empty database -- so the
answers below were "none", "unknown" or "not reopened", all of them plausible -- and a
``%41`` made them fail to open at all.
"""

from __future__ import annotations

from tests.helpers.odd_home_authority import (
    MARKER_CRITERION,
    NODE_ID,
    PROJECT_ID,
    PUSHED_WORK_ORDER_ID,
    SHA,
    WORK_ORDER_ID,
)


def test_the_admission_and_criteria_readers_count_the_seeded_tasks(odd_home) -> None:
    from core.work_orders.admission import attribution_reach
    from core.work_orders.task_criteria_measure import declared_reason_tasks, measure
    from core.work_orders.unverified_summary import project_unverified_summary

    reach = attribution_reach(odd_home.db)
    assert reach["status"] == "computed"
    assert reach["open_work_orders"] == 1  # the pushed one is not open
    assert reach["undeclared_ids"] == [WORK_ORDER_ID]

    measured = measure(odd_home.db)
    assert measured["status"] == "computed", measured
    assert measured["total_tasks"] == 3
    assert (measured["without_criterion"], measured["of_those_declared"]) == (2, 1)

    declared = declared_reason_tasks(odd_home.db, project_id=PROJECT_ID)
    assert declared["status"] == "computed", declared

    summary = project_unverified_summary(
        PROJECT_ID, planning_root=odd_home.home / "planning", db_path=odd_home.db
    )
    # Read the two non-closed work orders; no ledger is recorded, so nothing is unverified,
    # and no "note" says the authority could not be read.
    assert "note" not in summary, summary
    assert summary["total"] == 0


def test_the_work_order_context_readers_find_the_seeded_work_order(odd_home) -> None:
    from core.work_orders.delivery_boundary import _work_order_is_reopened
    from core.work_orders.direction_context import build_direction_context
    from core.work_orders.escalation import _resolve_wo_by_prefix
    from core.work_orders.project_roots import resolve_project_roots
    from core.work_orders.range_attribution import _ownership_index

    # in_progress is not terminal, so the work order reads as reopened; an unreadable
    # authority answers False, which is the wrong answer given for the right-looking reason.
    assert _work_order_is_reopened(WORK_ORDER_ID, db_path=odd_home.db) is True

    text, note = build_direction_context(WORK_ORDER_ID, db_path=odd_home.db)
    assert note is None or "unavailable" not in note, note
    assert "Odd milestone" in text

    assert _resolve_wo_by_prefix(WORK_ORDER_ID[:8], odd_home.db) == WORK_ORDER_ID

    roots = resolve_project_roots(WORK_ORDER_ID, odd_home.db, discover=False)
    assert roots.declared == odd_home.repo, roots.reason

    assert _ownership_index(odd_home.db, exclude=WORK_ORDER_ID, strict=True) == {
        SHA: PUSHED_WORK_ORDER_ID
    }


def test_the_health_and_findings_readers_see_the_seeded_rows(odd_home, tmp_path) -> None:
    import sqlite3

    from core.findings.collect import from_audit_markdown, from_security_events
    from core.health.main_ci_watch import nodes_already_filed, work_orders_awaiting_ci

    assert [w["work_order_id"] for w in work_orders_awaiting_ci(odd_home.db)] == [
        PUSHED_WORK_ORDER_ID
    ]
    filed = nodes_already_filed(odd_home.db, WORK_ORDER_ID)
    assert NODE_ID in filed and MARKER_CRITERION.split()[0] in filed

    assert [f.title for f in from_security_events(odd_home.db, PROJECT_ID)] == ["a finding"]

    files_db = odd_home.home / "files.db"
    conn = sqlite3.connect(files_db)
    conn.execute(
        "CREATE TABLE ds_files (name TEXT, content TEXT, project_id TEXT, created_at TEXT,"
        " version INTEGER)"
    )
    conn.commit()
    conn.close()
    # An empty table is read as empty; what is asserted is that the open itself works.
    assert from_audit_markdown(files_db, PROJECT_ID) == []


def test_the_analytics_and_backup_readers_see_the_seeded_database(odd_home, monkeypatch) -> None:
    from core.analytics import aggregate_metrics
    from core.event_store.project_attribution import client_rollup
    from interfaces.cli.studio_backup import _sqlite_metadata

    monkeypatch.setattr("core.config.database._default_db_path", lambda: odd_home.db)
    conn = aggregate_metrics._connect_source()
    try:
        assert conn.execute("SELECT COUNT(*) FROM business_work_orders").fetchone()[0] == 2
    finally:
        conn.close()

    rollup = client_rollup(db_path=odd_home.db)
    assert [(b["client"], b["events"]) for b in rollup["by_client"]] == [("Acme", 1)]

    meta = _sqlite_metadata(odd_home.db)
    assert meta["table_count"] > 40, meta
