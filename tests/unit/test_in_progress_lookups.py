"""The two authority reads token attribution needs: the running work order, and its tasks."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from core.work_orders.in_progress import in_progress_task_ids, in_progress_work_order_id


def _authority(tmp_path: Path) -> Path:
    db = tmp_path / "studio.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE business_work_orders"
        " (work_order_id TEXT, project_id TEXT, status TEXT, started_at TEXT)"
    )
    conn.execute("CREATE TABLE business_tasks (task_id TEXT, work_order_id TEXT, status TEXT)")
    conn.executemany(
        "INSERT INTO business_work_orders VALUES (?, ?, ?, ?)",
        [
            ("wo-old", "p1", "in_progress", "2026-01-01T00:00:00Z"),
            ("wo-new", "p1", "in_progress", "2026-02-01T00:00:00Z"),
            ("wo-done", "p1", "complete", "2026-03-01T00:00:00Z"),
            ("wo-other", "p2", "in_progress", "2026-04-01T00:00:00Z"),
        ],
    )
    conn.executemany(
        "INSERT INTO business_tasks VALUES (?, ?, ?)",
        [
            ("t1", "wo-new", "in_progress"),
            ("t2", "wo-new", "in_progress"),
            ("t3", "wo-new", "complete"),
            ("t4", "wo-old", "in_progress"),
        ],
    )
    conn.commit()
    conn.close()
    return db


def test_the_most_recently_started_in_progress_work_order_of_the_project_is_returned(tmp_path):
    db = _authority(tmp_path)
    assert in_progress_work_order_id("p1", db_path=db) == "wo-new"
    assert in_progress_work_order_id("p2", db_path=db) == "wo-other"


def test_a_project_with_nothing_running_has_no_work_order(tmp_path):
    db = _authority(tmp_path)
    assert in_progress_work_order_id("p3", db_path=db) is None
    assert in_progress_work_order_id("", db_path=db) is None


def test_every_in_progress_task_of_the_work_order_is_listed_and_no_other(tmp_path):
    db = _authority(tmp_path)
    assert sorted(in_progress_task_ids("wo-new", db_path=db)) == ["t1", "t2"]
    assert in_progress_task_ids("wo-old", db_path=db) == ["t4"]
    assert in_progress_task_ids("", db_path=db) == []


def test_an_absent_or_unreadable_authority_answers_nothing_instead_of_raising(tmp_path):
    missing = tmp_path / "nope.db"
    assert in_progress_work_order_id("p1", db_path=missing) is None
    assert in_progress_task_ids("wo-new", db_path=missing) == []
    assert not missing.exists(), "a read must never create the authority"

    empty = tmp_path / "empty.db"
    sqlite3.connect(str(empty)).close()  # a file with no tables
    assert in_progress_work_order_id("p1", db_path=empty) is None
    assert in_progress_task_ids("wo-new", db_path=empty) == []
