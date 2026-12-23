"""A gate summary stores the capability, and a raw command is not a row."""

from __future__ import annotations

import json
import sqlite3

from interfaces.cli.ds import main

_HONEST = json.dumps(
    [
        {
            "tool": "Bash",
            "argument_shape": "run_commands",
            "decision": "deny",
            "owner_confirmed": False,
        },
        {
            "tool": "Edit",
            "argument_shape": "edit_files",
            "decision": "allow",
            "owner_confirmed": True,
        },
    ]
)


def _record(home, decisions: str, token: str = "dc-gate-1", *extra: str) -> int:
    return main(
        [
            "--home",
            str(home),
            "gate",
            "record",
            "--session",
            "session-1",
            "--report-token",
            token,
            "--decisions",
            decisions,
            "--profile",
            "builder",
            *extra,
        ]
    )


def _rows(home, token: str = "dc-gate-1") -> list[str]:
    db = home / "state" / "studio.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(db)
    try:
        try:
            found = conn.execute(
                "SELECT payload FROM ai_canonical_events WHERE event_id = ?",
                (token,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()
    return [row[0] for row in found]


def test_a_capability_is_stored_and_the_counts_are_computed(tmp_path):
    home = tmp_path / "home"
    assert _record(home, _HONEST) == 0
    rows = _rows(home)
    assert len(rows) == 1
    payload = json.loads(rows[0])
    assert payload["profile"] == "builder"
    assert payload["allow_count"] == 1
    assert payload["deny_count"] == 1
    assert payload["ask_count"] == 0
    assert payload["owner_count"] == 1
    assert payload["decisions"][0]["argument_shape"] == "run_commands"
    assert "git status" not in rows[0]
    assert _record(home, _HONEST) == 0
    assert len(_rows(home)) == 1


def test_a_raw_command_is_not_a_row(tmp_path):
    home = tmp_path / "home"
    for shape in ("rm -rf /", "git status"):
        decisions = json.dumps(
            [
                {
                    "tool": "Bash",
                    "argument_shape": shape,
                    "decision": "deny",
                    "owner_confirmed": False,
                }
            ]
        )
        assert _record(home, decisions, token="dc-raw") == 2
    assert _rows(home, "dc-raw") == []


def test_an_empty_decision_list_is_not_a_row(tmp_path):
    home = tmp_path / "home"
    assert _record(home, "[]", token="dc-empty") == 2
    assert _rows(home, "dc-empty") == []
