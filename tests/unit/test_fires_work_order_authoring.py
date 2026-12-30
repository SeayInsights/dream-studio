"""Fires-tests for the work-order authoring and queue rules.

Each test PLANTS the violation the rule forbids and drives the real guard to see it
refuse (or, for the queue, to order). The existing tests for these rules either assert on
configuration (an argparse ``required`` flag), re-implement the guard's query in the test,
or start from a hand-built event instead of the door. These go through the door.

Covers:

* the-queue-is-ordered-by-priority-then-age
* every-node-in-the-prompt-chain-carries-its-own-prompt
* work-order-declares-module-boundary
* work-order-description-is-persisted
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.config.sqlite_bootstrap import bootstrap_database

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-10-20T00:00:00+00:00"
PROJECT_ID = "p-fires-authoring"
MILESTONE_ID = "m-fires-authoring"
PROMPT = (
    "Wire the attribution the emitter already resolved into the fact table, so the cost"
    " per work order stops reading zero on the dashboard."
)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    target = tmp_path / "studio.db"
    bootstrap_database(target)
    conn = sqlite3.connect(str(target))
    try:
        conn.execute(
            "INSERT INTO business_projects"
            " (project_id, name, description, status, created_at, updated_at)"
            " VALUES (?, 'Fires', '', 'active', ?, ?)",
            (PROJECT_ID, NOW, NOW),
        )
        conn.execute(
            "INSERT INTO business_milestones"
            " (milestone_id, project_id, title, status, order_index, created_at, updated_at)"
            " VALUES (?, ?, 'M', 'active', 0, ?, ?)",
            (MILESTONE_ID, PROJECT_ID, NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()
    return target


@pytest.fixture
def patched_paths(db_path: Path, tmp_path: Path):
    fake = MagicMock()
    fake.sqlite_path = db_path
    fake.source_root = REPO_ROOT
    fake.dream_studio_home = tmp_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake):
        yield fake


def _insert_work_order(db_path: Path, wo_id: str, *, priority: str, created_at: str) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO business_work_orders"
            " (work_order_id, project_id, milestone_id, title, description, status,"
            " work_order_type, created_at, updated_at, priority)"
            " VALUES (?, ?, ?, ?, ?, 'created', 'infrastructure', ?, ?, ?)",
            (wo_id, PROJECT_ID, MILESTONE_ID, wo_id, PROMPT, created_at, created_at, priority),
        )
        conn.commit()
    finally:
        conn.close()


# -- the-queue-is-ordered-by-priority-then-age ---------------------------------


def test_the_real_queue_lists_a_new_defect_ahead_of_older_ordinary_work(
    patched_paths, db_path: Path, tmp_path: Path
) -> None:
    """Plant the FIFO failure: a defect registered today beside older normal and backlog
    work, and two blockers of different ages. The real `list_work_orders` (what `ds
    work-order next` reads) must put them blockers-oldest-first, then the defect, then
    the older normal work, then the backlog."""
    from core.work_orders.queries import list_work_orders

    _insert_work_order(db_path, "old-backlog", priority="backlog", created_at="2026-01-01")
    _insert_work_order(db_path, "old-normal", priority="normal", created_at="2026-01-02")
    _insert_work_order(db_path, "new-blocker", priority="blocker", created_at="2026-09-23")
    _insert_work_order(db_path, "older-blocker", priority="blocker", created_at="2026-09-22")
    _insert_work_order(db_path, "new-defect", priority="defect", created_at="2026-09-23")

    listed = list_work_orders(
        project_id=PROJECT_ID, source_root=REPO_ROOT, dream_studio_home=tmp_path
    )

    assert [w["id"] for w in listed["work_orders"]] == [
        "older-blocker",
        "new-blocker",
        "new-defect",
        "old-normal",
        "old-backlog",
    ]


# -- every-node-in-the-prompt-chain-carries-its-own-prompt ---------------------


def test_a_milestone_with_no_description_is_refused_at_the_door() -> None:
    """The refusal precedes any database access, so there is nothing to set up: the empty
    description is the whole plant."""
    from core.milestones.mutations import create_milestone

    result = create_milestone(
        project_id="p-1", title="A title", description="", source_root=Path(".")
    )

    assert result["ok"] is False
    assert "description is required" in result["error"]


def test_a_work_order_with_no_description_is_refused_at_the_door() -> None:
    from core.work_orders.mutations import create_work_order

    result = create_work_order(
        project_id="p-1",
        milestone_id="m-1",
        title="A title",
        description="",
        source_root=Path("."),
    )

    assert result["ok"] is False
    assert "description is required" in result["error"]


# -- work-order-declares-module-boundary ---------------------------------------


def test_the_cli_refuses_to_create_a_work_order_without_a_module_boundary(
    tmp_path: Path, capsys
) -> None:
    """Run the real `ds work-order create` parser with every argument but the boundary.
    argparse exits 2 naming the missing flag; the door minted nothing."""
    from interfaces.cli.ds import main

    with pytest.raises(SystemExit) as raised:
        main(
            [
                "--home",
                str(tmp_path),
                "work-order",
                "create",
                PROJECT_ID,
                "--milestone",
                MILESTONE_ID,
                "--title",
                "No boundary",
                "--description",
                PROMPT,
            ]
        )

    assert raised.value.code == 2
    assert "--module-boundary" in capsys.readouterr().err


# -- work-order-description-is-persisted ---------------------------------------


def test_a_description_given_to_the_door_is_stored_on_the_row(
    patched_paths, db_path: Path, tmp_path: Path
) -> None:
    """Through the whole path the rule is about: `create_work_order` emits the event, the
    real projection materialises it, and the description (with the boundary composed in)
    is on the row. The seam test starts from a hand-built event, so it cannot see the
    emitter dropping the field, which is exactly how 443 of 920 were lost."""
    from core.projections.work_order_projection import WorkOrderProjection
    from core.work_orders import boundary
    from core.work_orders.mutations import create_work_order

    captured: list[dict] = []
    with patch("spool.writer.write_event", side_effect=lambda d, root=None: captured.append(d)):
        result = create_work_order(
            project_id=PROJECT_ID,
            milestone_id=MILESTONE_ID,
            title="Keep the description",
            description=PROMPT,
            module_boundary=["core/gates", "tests/unit"],
            source_root=REPO_ROOT,
            dream_studio_home=tmp_path,
        )
    assert result["ok"] is True, result
    created = next(e for e in captured if e["event_type"] == "work_order.created")
    event = {
        "event_id": str(uuid.uuid4()),
        "event_type": "work_order.created",
        "event_timestamp": NOW,
        "trace": created["trace"],
        "payload": {**created["payload"], "work_order_id": result["work_order_id"]},
        "correlation_id": None,
        "project_id": PROJECT_ID,
        "milestone_id": MILESTONE_ID,
        "work_order_id": result["work_order_id"],
        "_source": "business",
    }
    conn = sqlite3.connect(str(db_path))
    try:
        WorkOrderProjection().handle(event, conn)
        conn.commit()
        stored = conn.execute(
            "SELECT description FROM business_work_orders WHERE work_order_id = ?",
            (result["work_order_id"],),
        ).fetchone()
    finally:
        conn.close()

    assert stored is not None, "the work order never reached the table"
    assert stored[0], "the description the door was given was discarded"
    assert PROMPT in stored[0]
    assert boundary.boundary_globs(stored[0]) == ["core/gates", "tests/unit"]
