"""Governed Board edits use the work-order writers and confirm one request at a time."""

from __future__ import annotations

import json
import sqlite3

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from core.work_orders.board_changes import board_change

OLD = "2026-01-01T00:00:00Z"


@pytest.fixture
def board_home(tmp_path, monkeypatch):
    db = tmp_path / "state" / "studio.db"
    db.parent.mkdir(parents=True)
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(tmp_path))
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "spool-root"))
    bootstrap_database(db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at)"
            " VALUES ('p1', 'Board', '', 'active', ?, ?)",
            (OLD, OLD),
        )
        conn.execute(
            "INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at)"
            " VALUES ('p2', 'Elsewhere', '', 'active', ?, ?)",
            (OLD, OLD),
        )
        conn.execute(
            "INSERT INTO business_work_orders"
            " (work_order_id, project_id, title, status, created_at, updated_at, last_updated_at)"
            " VALUES ('w1', 'p1', 'One', 'in_progress', ?, ?, ?)",
            (OLD, OLD, OLD),
        )
        conn.execute(
            "INSERT INTO business_work_orders"
            " (work_order_id, project_id, title, status, created_at, updated_at, last_updated_at)"
            " VALUES ('w2', 'p2', 'Two', 'closed', ?, ?, ?)",
            (OLD, OLD, OLD),
        )
        conn.execute(
            "INSERT INTO business_work_orders"
            " (work_order_id, project_id, title, status, created_at, updated_at, last_updated_at)"
            " VALUES ('w3', 'p1', 'Three', 'in_progress', ?, ?, ?)",
            (OLD, OLD, OLD),
        )
    return tmp_path, db


def change(home, **overrides):
    kwargs = dict(
        project_id="p1",
        work_order_id="w1",
        action="set_order",
        expected_status="in_progress",
        expected_updated_at=OLD,
        request_id="board-1",
        caller="Dream Command operator",
        value="20",
        source_root=home,
        dream_studio_home=home,
    )
    kwargs.update(overrides)
    return board_change(**kwargs)


def test_board_write_is_versioned_scoped_and_read_back(board_home):
    home, db = board_home
    wrong_project = change(home, project_id="p2", request_id="wrong-project")
    assert wrong_project["ok"] is False
    assert "selected project" in wrong_project["error"]
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT sequence_order FROM business_work_orders WHERE work_order_id = 'w1'"
        ).fetchone() == (None,)
        assert (
            conn.execute(
                "SELECT 1 FROM business_work_order_artifacts"
                " WHERE work_order_id = 'w1' AND instance_key = 'board:wrong-project'"
            ).fetchone()
            is None
        )

    result = change(home)
    assert result["ok"] is True, result
    assert result["sequence_order"] == 20
    assert result["updated_at"] != OLD

    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT sequence_order, status FROM business_work_orders WHERE work_order_id = 'w1'"
        ).fetchone()
        artifact = conn.execute(
            "SELECT content FROM business_work_order_artifacts"
            " WHERE work_order_id = 'w1' AND instance_key = 'board:board-1'"
        ).fetchone()
    assert row == (20, "in_progress")
    assert json.loads(artifact[0])["caller"] == "Dream Command operator"
    assert change(home)["already_confirmed"] is True
    assert change(home, caller="different client")["ok"] is False
    assert change(home, value="50")["ok"] is False
    assert change(home, request_id="board-2")["ok"] is False  # stale version
    assert change(home, request_id="board-3", project_id="p2")["ok"] is False

    next_change = change(
        home, request_id="board-4", expected_updated_at=result["updated_at"], value="30"
    )
    assert next_change["ok"] is True, next_change
    retry = change(home)
    assert retry["ok"] is False
    assert "changed since" in retry["error"]
    assert retry["stored"]["sequence_order"] == 30


def test_event_failure_rolls_back_the_board_change(board_home, monkeypatch):
    home, db = board_home
    import spool.writer

    def fail(_event):
        raise OSError("spool unavailable")

    monkeypatch.setattr(spool.writer, "write_event", fail)
    result = change(home)
    assert result["ok"] is False
    assert "spool unavailable" in result["error"]
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT sequence_order FROM business_work_orders WHERE work_order_id = 'w1'"
        ).fetchone() == (None,)
        assert (
            conn.execute(
                "SELECT 1 FROM business_work_order_artifacts WHERE instance_key = 'board:board-1'"
            ).fetchone()
            is None
        )


def test_artifact_failure_cannot_emit_a_rolled_back_board_event(board_home, monkeypatch):
    home, db = board_home
    import spool.writer

    emitted = []
    monkeypatch.setattr(spool.writer, "write_event", lambda event: emitted.append(event))
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TRIGGER refuse_board_marker BEFORE INSERT ON business_work_order_artifacts "
            "WHEN NEW.instance_key LIKE 'board:%' BEGIN SELECT RAISE(ABORT, 'marker failed'); END"
        )
    result = change(home)
    assert result["ok"] is False
    assert "marker failed" in result["error"]
    assert emitted == []
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT sequence_order FROM business_work_orders WHERE work_order_id = 'w1'"
        ).fetchone() == (None,)


def test_review_transition_uses_the_domain_phase_writer(board_home):
    home, db = board_home
    result = change(home, action="review", value="Ready for a human review")
    assert result["ok"] is True, result
    assert result["status"] == "in_review"
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT status FROM business_work_orders WHERE work_order_id = 'w1'"
        ).fetchone() == ("in_review",)


def test_block_unblock_and_dependency_edges_use_the_same_guarded_contract(board_home):
    home, db = board_home
    blocked = change(home, action="block", value="Waiting for approval")
    assert blocked["ok"] is True, blocked
    assert blocked["status"] == "blocked"
    unblocked = change(
        home,
        action="unblock",
        value="",
        request_id="board-2",
        expected_status="blocked",
        expected_updated_at=blocked["updated_at"],
    )
    assert unblocked["ok"] is True, unblocked
    assert unblocked["status"] == "in_progress"
    added = change(
        home,
        action="add_dep",
        value="w3",
        request_id="board-3",
        expected_updated_at=unblocked["updated_at"],
    )
    assert added["ok"] is True, added
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT 1 FROM work_order_dependencies WHERE work_order_id = 'w1' AND depends_on_id = 'w3'"
        ).fetchone()
    removed = change(
        home,
        action="remove_dep",
        value="w3",
        request_id="board-4",
        expected_updated_at=added["updated_at"],
    )
    assert removed["ok"] is True, removed
    with sqlite3.connect(db) as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM work_order_dependencies WHERE work_order_id = 'w1' AND depends_on_id = 'w3'"
            ).fetchone()
            is None
        )


def test_dependency_scope_and_cycles_are_refused(board_home):
    home, db = board_home
    assert "selected project" in change(home, action="add_dep", value="w2")["error"]
    first = change(home, action="add_dep", value="w3")
    assert first["ok"] is True, first
    cycle = change(home, action="add_dep", work_order_id="w3", value="w1", request_id="cycle-1")
    assert "cycle" in cycle["error"]
    with sqlite3.connect(db) as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM work_order_dependencies WHERE work_order_id = 'w3'"
            ).fetchone()
            is None
        )


def test_cli_exposes_the_same_confirmed_write(board_home, capsys):
    home, _db = board_home
    from interfaces.cli.ds import main

    state_rc = main(["--home", str(home), "work-order", "board-state", "w1", "--project", "p1"])
    state = json.loads(capsys.readouterr().out)
    assert state_rc == 0
    assert state["status"] == "in_progress"
    assert state["version"] == OLD

    rc = main(
        [
            "--home",
            str(home),
            "work-order",
            "board-change",
            "w1",
            "--project",
            "p1",
            "--action",
            "set_order",
            "--expected-status",
            "in_progress",
            "--expected-updated-at",
            state["version"],
            "--request-id",
            "cli-1",
            "--caller",
            "operator",
            "--value",
            "30",
        ]
    )
    output = capsys.readouterr().out
    assert rc == 0, output
    assert json.loads(output)["sequence_order"] == 30
