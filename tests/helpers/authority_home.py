"""A temp-home authority and the real work-order paths over it, for the rule tests.

Rule ``tests-run-by-a-different-agent``: the tests that prove who may close a work order drive the
real mutations, the real projection and the real close over a temporary home, never a copy of
them. This is the shared setup.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from pathlib import Path

from core.config.sqlite_bootstrap import bootstrap_database
from core.verified_runs.run_id import RUN_ID_ENV

_NOW = "2026-01-01T00:00:00.000000Z"
_PASSING_CHECK = "TEST-CHECK: cmd: git --version"


def authority_home(tmp_path, monkeypatch) -> Iterator[tuple[Path, Path]]:
    """A temp home wired as the authority for the mutations, the projection and the close."""
    from core.config.database import DatabaseRuntime

    home = tmp_path / "home"
    db = home / "state" / "studio.db"
    db.parent.mkdir(parents=True)
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(home))
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(home / "events"))
    monkeypatch.delenv(RUN_ID_ENV, raising=False)
    DatabaseRuntime.reset_instance()
    bootstrap_database(db)
    yield home, db
    DatabaseRuntime.reset_instance()


def seed_work_order(db: Path, home: Path, criteria: str = _PASSING_CHECK) -> tuple[str, list[str]]:
    """A work order at ``pushed`` with two pending tasks, each carrying a passing TEST-CHECK."""
    project_id, milestone_id, wo = (str(uuid.uuid4()) for _ in range(3))
    tasks = [str(uuid.uuid4()), str(uuid.uuid4())]
    conn = sqlite3.connect(str(db))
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
        (wo, project_id, milestone_id, "Test WO", "desc", "cleanup", _NOW, _NOW, _NOW),
    )
    for index, task in enumerate(tasks):
        conn.execute(
            "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description,"
            " acceptance_criteria, status, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,'pending',?,?)",
            (task, wo, project_id, f"T{index}", "desc", criteria, _NOW, _NOW),
        )
    conn.commit()
    conn.close()
    return wo, tasks


def do_the_work(home: Path, wo: str, tasks: list[str]) -> None:
    """Start and complete every task through the real mutations, as whichever run is current."""
    from core.work_orders.mutations import mark_task_done, start_task

    for task in tasks:
        started = start_task(
            work_order_id=wo, task_id=task, source_root=home, dream_studio_home=home
        )
        assert started["ok"] is True, started
        done = mark_task_done(
            work_order_id=wo, task_id=task, source_root=home, dream_studio_home=home
        )
        assert done["ok"] is True, done


def close(home: Path, wo: str, **kwargs):
    from core.work_orders.close import close_work_order

    return close_work_order(
        work_order_id=wo,
        source_root=home,
        dream_studio_home=home,
        planning_root=home / "planning",
        **kwargs,
    )


def refusals(result: dict) -> str:
    assert result["ok"] is False, f"the close was expected to be refused: {result}"
    return " | ".join(f for f in result.get("failures", []) if f.startswith("executable_ac"))


def spooled(home: Path, event_type: str) -> list[dict]:
    found = []
    for path in (home / "events").rglob("*.json"):
        event = json.loads(path.read_text(encoding="utf-8"))
        if event.get("event_type") == event_type:
            found.append(event)
    return found


def status(db: Path, wo: str) -> str:
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(
            "SELECT status FROM business_work_orders WHERE work_order_id = ?", (wo,)
        ).fetchone()[0]
    finally:
        conn.close()
