"""A session turn is recorded for any provider, and an unpriced model is not $0."""

from __future__ import annotations

import json
import sqlite3

from interfaces.cli.ds import main


def _record(home, *extra: str) -> int:
    return main(
        [
            "--home",
            str(home),
            "usage",
            "record",
            "--provider",
            "ollama",
            "--model",
            "llama3.2:latest",
            "--session",
            "session-1",
            "--report-token",
            "dc-local-1",
            "--input",
            "12",
            "--output",
            "4",
            *extra,
        ]
    )


def _payload(home, token: str = "dc-local-1") -> dict:
    db = home / "state" / "studio.db"
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT payload FROM ai_canonical_events WHERE event_id = ?",
            (token,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    return json.loads(row[0])


def test_a_local_model_is_recorded_and_its_cost_is_empty(tmp_path):
    home = tmp_path / "home"
    assert _record(home) == 0
    payload = _payload(home)
    assert payload["provider"] == "ollama"
    assert payload["model"] == "llama3.2:latest"
    assert payload["input_tokens"] == 12
    assert payload["output_tokens"] == 4
    assert payload["cost_usd"] is None
    assert payload["cost_status"] == "unpriced"
    assert payload["granularity"] == "session_turn"


def test_a_turn_with_no_tokens_is_not_a_row(tmp_path):
    home = tmp_path / "home"
    code = main(
        [
            "--home",
            str(home),
            "usage",
            "record",
            "--provider",
            "grok",
            "--model",
            "grok-4",
            "--session",
            "s",
            "--report-token",
            "dc-zero",
            "--input",
            "0",
            "--output",
            "0",
        ]
    )
    assert code == 2
    db = home / "state" / "studio.db"
    if db.exists():
        conn = sqlite3.connect(db)
        try:
            count = conn.execute("SELECT COUNT(*) FROM ai_canonical_events").fetchone()[0]
        except sqlite3.OperationalError:
            count = 0
        finally:
            conn.close()
        assert count == 0


def test_the_same_report_token_does_not_add_a_second_row(tmp_path):
    home = tmp_path / "home"
    assert _record(home) == 0
    assert _record(home) == 0
    conn = sqlite3.connect(home / "state" / "studio.db")
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM ai_canonical_events WHERE event_id = ?",
            ("dc-local-1",),
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1


def test_a_priced_claude_model_stores_a_cost(tmp_path):
    home = tmp_path / "home"
    code = main(
        [
            "--home",
            str(home),
            "usage",
            "record",
            "--provider",
            "claude",
            "--model",
            "claude-sonnet-5",
            "--session",
            "s",
            "--report-token",
            "dc-claude-1",
            "--input",
            "1000000",
            "--output",
            "0",
        ]
    )
    assert code == 0
    payload = _payload(home, "dc-claude-1")
    assert payload["cost_status"] == "priced"
    assert payload["cost_usd"] is not None
    assert payload["cost_usd"] > 0
