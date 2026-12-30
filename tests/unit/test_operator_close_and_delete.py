"""The operator can close in their own words, and can delete a work order.

Both are recorded. Neither marks a task done, and neither convenes a grader.
An ordinary close still refuses to skip the phase chain.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database

PROJECT_ID = "abababab-abab-abab-abab-abababababab"
WO_ID = "cdcdcdcd-cdcd-cdcd-cdcd-cdcdcdcdcdcd"
TASK_ID = "efefefef-efef-efef-efef-efefefefefef"
NOW = "2026-09-23T00:00:00+00:00"


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    db = home / "state" / "studio.db"
    db.parent.mkdir(parents=True)
    bootstrap_database(db)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, project_path,"
        " created_at, updated_at) VALUES (?, 'P', 'd', 'active', ?, ?, ?)",
        (PROJECT_ID, str(tmp_path), NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
        " description, status, work_order_type, created_at, updated_at)"
        " VALUES (?, ?, NULL, 'WO-OPERATOR', 'd', 'in_progress', 'infrastructure', ?, ?)",
        (WO_ID, PROJECT_ID, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description,"
        " status, created_at, updated_at) VALUES (?, ?, ?, 'still open', '', 'pending', ?, ?)",
        (TASK_ID, WO_ID, PROJECT_ID, NOW, NOW),
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(home))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(home / "events"))
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    return home


def _status(home: Path) -> tuple[str, str]:
    conn = sqlite3.connect(str(home / "state" / "studio.db"))
    try:
        wo = conn.execute(
            "SELECT status FROM business_work_orders WHERE work_order_id = ?", (WO_ID,)
        ).fetchone()[0]
        task = conn.execute(
            "SELECT status FROM business_tasks WHERE task_id = ?", (TASK_ID,)
        ).fetchone()[0]
        return wo, task
    finally:
        conn.close()


def _events(home: Path, event_type: str) -> list[dict]:
    found = []
    root = home / "events"
    if not root.exists():
        return found
    for path in root.rglob("*.json"):
        event = json.loads(path.read_text(encoding="utf-8"))
        if event.get("event_type") == event_type:
            found.append(event)
    return found


def _forbid_graders(monkeypatch) -> None:
    def _boom(*_args, **_kwargs):
        raise AssertionError("an operator close convened a grader")

    monkeypatch.setattr("core.work_orders.verify.verify_work_order", _boom)


def test_operator_message_closes_from_in_progress_and_leaves_the_task_open(home, monkeypatch):
    from core.work_orders.close import close_work_order

    from core.work_orders.close_grant import grant

    _forbid_graders(monkeypatch)
    words = "This was finished last week. Stop grading it."
    # A message close needs the operator's grant for this work order and reason kind
    # (tests/unit/test_message_close_needs_the_operator.py holds the refusals).
    assert grant(
        WO_ID,
        "already-concluded",
        words,
        db_path=home / "state" / "studio.db",
        granted_by="operator",
        via="terminal",
    )["ok"]
    result = close_work_order(
        work_order_id=WO_ID,
        operator_message=words,
        reason_kind="already-concluded",
        source_root=home,
        dream_studio_home=home,
    )

    assert result["ok"] is True
    assert result["status"] == "closed"
    assert result["forced"] is False
    assert result["operator_message"] == words
    assert result["graders_convened"] is False
    assert result["tasks_left_open"] == 1
    assert result["from_status"] == "in_progress"
    assert _status(home) == ("closed", "pending")

    [event] = _events(home, "work_order.closed")
    assert event["payload"]["operator_message"] == words
    assert event["payload"]["forced"] is False
    assert event["payload"]["from_status"] == "in_progress"

    conn = sqlite3.connect(str(home / "state" / "studio.db"))
    try:
        stored = conn.execute(
            "SELECT content FROM business_work_order_artifacts"
            " WHERE work_order_id = ? AND kind = 'operator_decision' AND instance_key = 'close'",
            (WO_ID,),
        ).fetchone()
    finally:
        conn.close()
    assert stored is not None
    assert json.loads(stored[0])["message"] == words


def test_a_blank_message_does_not_close(home):
    from core.work_orders.close import close_work_order

    result = close_work_order(
        work_order_id=WO_ID,
        operator_message="   ",
        source_root=home,
        dream_studio_home=home,
    )
    assert result["ok"] is False
    assert _status(home)[0] == "in_progress"


def test_operator_message_does_not_combine_with_force(home):
    from core.work_orders.close import close_work_order

    result = close_work_order(
        work_order_id=WO_ID,
        operator_message="done",
        force=True,
        source_root=home,
        dream_studio_home=home,
    )
    assert result["ok"] is False
    assert _status(home)[0] == "in_progress"


def test_a_close_without_a_message_still_cannot_skip_the_phase(home, monkeypatch):
    from core.work_orders.close import close_work_order

    _forbid_graders(monkeypatch)
    result = close_work_order(
        work_order_id=WO_ID,
        source_root=home,
        dream_studio_home=home,
    )
    assert result["ok"] is False
    assert result.get("phase_refused") is True
    assert _status(home) == ("in_progress", "pending")
    assert _events(home, "work_order.closed") == []


def test_delete_records_the_reason_and_does_not_mark_the_task_done(home, monkeypatch):
    from core.work_orders.mutations import delete_work_order

    _forbid_graders(monkeypatch)
    reason = "This work order was filed by a review and does not need to be done."
    result = delete_work_order(
        work_order_id=WO_ID,
        reason=reason,
        source_root=home,
        dream_studio_home=home,
    )

    assert result["ok"] is True
    assert result["status"] == "deleted"
    assert result["reason"] == reason
    assert result["tasks_deleted"] == [{"task_id": TASK_ID, "from_status": "pending"}]
    assert _status(home) == ("deleted", "deleted")

    [task_event] = _events(home, "task.deleted")
    assert task_event["payload"]["from_status"] == "pending"
    assert task_event["payload"]["deletion_context"] == "operator_work_order_delete"
    assert task_event["trace"]["task_id"] == TASK_ID

    [wo_event] = _events(home, "work_order.deleted")
    assert wo_event["payload"]["reason"] == reason
    assert wo_event["payload"]["deletion_context"] == "operator"
    assert wo_event["payload"]["work_order_id"] == WO_ID
    assert wo_event["payload"]["project_id"] == PROJECT_ID


def test_delete_refuses_a_blank_reason_and_a_missing_work_order(home):
    from core.work_orders.mutations import delete_work_order

    blank = delete_work_order(
        work_order_id=WO_ID, reason="  ", source_root=home, dream_studio_home=home
    )
    assert blank["ok"] is False
    assert _status(home) == ("in_progress", "pending")

    missing = delete_work_order(
        work_order_id="nope", reason="gone", source_root=home, dream_studio_home=home
    )
    assert missing["ok"] is False


def test_the_cli_exposes_delete_and_close_message():
    import argparse

    from interfaces.cli.commands.work_order_dispatch import register

    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command")
    register(commands)
    work_order = commands.choices["work-order"]
    group = work_order._subparsers._group_actions[0]
    assert "delete" in group.choices
    close_help = " ".join(group.choices["close"].format_help().split())
    delete_help = " ".join(group.choices["delete"].format_help().split())
    assert "--reason-kind" in close_help and "grant-close" in close_help
    assert "agent must not supply it" in delete_help
    assert "grant-close" in group.choices

    close = parser.parse_args(["work-order", "close", WO_ID, "--message", "I am closing this."])
    assert close.operator_message == "I am closing this."
    deleted = parser.parse_args(
        ["work-order", "delete", WO_ID, "--reason", "It should not be here."]
    )
    assert deleted.reason == "It should not be here."
