"""The operator can close a milestone in their own words, and can delete one.

Closing does not mark an open work order done and does not convene a grader.
Deleting deletes the work orders under the milestone without marking their tasks done.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database

PROJECT_ID = "abababab-abab-abab-abab-abababababab"
MILESTONE_ID = "12121212-1212-1212-1212-121212121212"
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
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, status,"
        " order_index, created_at, updated_at) VALUES (?, ?, 'M', 'd', 'pending', 0, ?, ?)",
        (MILESTONE_ID, PROJECT_ID, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
        " description, status, work_order_type, created_at, updated_at)"
        " VALUES (?, ?, ?, 'WO-OPERATOR', 'd', 'in_progress', 'infrastructure', ?, ?)",
        (WO_ID, PROJECT_ID, MILESTONE_ID, NOW, NOW),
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


def _row(home: Path) -> tuple[str, str, str]:
    conn = sqlite3.connect(str(home / "state" / "studio.db"))
    try:
        milestone = conn.execute(
            "SELECT status FROM business_milestones WHERE milestone_id = ?",
            (MILESTONE_ID,),
        ).fetchone()[0]
        work_order = conn.execute(
            "SELECT status FROM business_work_orders WHERE work_order_id = ?",
            (WO_ID,),
        ).fetchone()[0]
        task = conn.execute(
            "SELECT status FROM business_tasks WHERE task_id = ?", (TASK_ID,)
        ).fetchone()[0]
        return milestone, work_order, task
    finally:
        conn.close()


def _events(home: Path, event_type: str) -> list[dict]:
    root = home / "events"
    if not root.exists():
        return []
    found = []
    for path in root.rglob("*.json"):
        event = json.loads(path.read_text(encoding="utf-8"))
        if event.get("event_type") == event_type:
            found.append(event)
    return found


def test_operator_message_closes_a_pending_milestone_and_leaves_the_work_order_open(home):
    from core.milestones.operator import close_on_operator_message

    words = "This milestone is done. Leave the open work order alone."
    result = close_on_operator_message(
        milestone_id=MILESTONE_ID,
        operator_message=words,
        source_root=home,
        dream_studio_home=home,
    )
    assert result["ok"] is True
    assert result["status"] == "complete"
    assert result["forced"] is False
    assert result["operator_message"] == words
    assert result["graders_convened"] is False
    assert result["work_orders_left_open"] == 1
    assert result["from_status"] == "pending"
    assert _row(home) == ("complete", "in_progress", "pending")

    [event] = _events(home, "milestone.completed")
    assert event["payload"]["operator_message"] == words
    assert event["payload"]["forced"] is False
    assert event["payload"]["from_status"] == "pending"
    assert event["payload"]["milestone_id"] == MILESTONE_ID


def test_a_blank_message_does_not_close_the_milestone(home):
    from core.milestones.operator import close_on_operator_message

    result = close_on_operator_message(
        milestone_id=MILESTONE_ID,
        operator_message="   ",
        source_root=home,
        dream_studio_home=home,
    )
    assert result["ok"] is False
    assert _row(home)[0] == "pending"
    assert _events(home, "milestone.completed") == []


def test_operator_message_does_not_combine_with_force(capsys):
    from interfaces.cli.commands.milestone import _milestone_close_on_message

    rc = _milestone_close_on_message(
        milestone_id=MILESTONE_ID,
        operator_message="done",
        force=True,
        source_root=Path("."),
        dream_studio_home=None,
    )
    assert rc == 1
    assert "does not combine with --force" in capsys.readouterr().out


def test_delete_records_the_reason_deletes_the_work_order_and_does_not_mark_the_task_done(home):
    from core.milestones.operator import delete_milestone

    reason = "This milestone was filed by a review and does not need to be done."
    result = delete_milestone(
        milestone_id=MILESTONE_ID,
        reason=reason,
        source_root=home,
        dream_studio_home=home,
    )
    assert result["ok"] is True
    assert result["status"] == "deleted"
    assert result["reason"] == reason
    assert result["work_orders_deleted"] == [WO_ID]
    assert _row(home) == ("deleted", "deleted", "deleted")

    [wo_event] = _events(home, "work_order.deleted")
    assert wo_event["payload"]["reason"] == reason
    assert wo_event["payload"]["deletion_context"] == "operator"
    [task_event] = _events(home, "task.deleted")
    assert task_event["payload"]["from_status"] == "pending"
    assert task_event["payload"]["deletion_context"] == "operator_work_order_delete"
    [event] = _events(home, "milestone.deleted")
    assert event["payload"]["reason"] == reason
    assert event["payload"]["deletion_context"] == "operator"
    assert event["payload"]["milestone_id"] == MILESTONE_ID


def test_delete_refuses_a_blank_reason_and_an_already_deleted_milestone(home):
    from core.milestones.operator import delete_milestone

    blank = delete_milestone(
        milestone_id=MILESTONE_ID,
        reason="  ",
        source_root=home,
        dream_studio_home=home,
    )
    assert blank["ok"] is False
    assert _row(home) == ("pending", "in_progress", "pending")

    missing = delete_milestone(
        milestone_id="00000000-0000-0000-0000-000000000000",
        reason="not here",
        source_root=home,
        dream_studio_home=home,
    )
    assert missing["ok"] is False

    deleted = delete_milestone(
        milestone_id=MILESTONE_ID,
        reason="remove it",
        source_root=home,
        dream_studio_home=home,
    )
    assert deleted["ok"] is True
    again = delete_milestone(
        milestone_id=MILESTONE_ID,
        reason="remove it again",
        source_root=home,
        dream_studio_home=home,
    )
    assert again["ok"] is False
    assert _row(home)[0] == "deleted"


def test_the_cli_exposes_milestone_delete_and_close_message():
    import argparse

    from interfaces.cli.commands.milestone import register

    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command")
    register(commands)
    milestone = commands.choices["milestone"]
    group = milestone._subparsers._group_actions[0]
    assert "delete" in group.choices
    close_help = " ".join(group.choices["close"].format_help().split())
    delete_help = " ".join(group.choices["delete"].format_help().split())
    assert "An agent must not supply it" in close_help
    assert "An agent must not supply it" in delete_help

    close = parser.parse_args(
        ["milestone", "close", MILESTONE_ID, "--message", "I am closing this."]
    )
    assert close.operator_message == "I am closing this."
    deleted = parser.parse_args(
        ["milestone", "delete", MILESTONE_ID, "--reason", "It should not be here."]
    )
    assert deleted.reason == "It should not be here."
