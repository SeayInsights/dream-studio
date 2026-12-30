from __future__ import annotations
import json
import sqlite3
import pytest


def test_ingestor_reads_spool_writes_sqlite(spool_root):
    """Ingestor reads from temp spool, writes to test SQLite DB, assert ai_canonical_events row."""
    from spool.writer import write_event
    from spool.ingestor import ingest

    db_path = spool_root / "studio.db"
    envelope = {
        "event_id": "int-test-001",
        "event_type": "prompt.lifecycle.submitted",
        "timestamp": "2026-05-15T12:00:00+00:00",
        "schema_version": 1,
        "payload": {"prompt_hash": "deadbeef", "raw_retained": False},
        "raw_prompt_retained": False,
        "raw_tool_output_retained": False,
    }
    write_event(envelope, root=spool_root)
    result = ingest(root=spool_root, db_path=db_path)

    assert result.processed == 1
    assert result.failed == 0

    # prompt.lifecycle.submitted routes to ai_canonical_events (WO-M: canonical_events retired)
    conn = sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT event_id, event_type FROM ai_canonical_events WHERE event_id = ?",
        ("int-test-001",),
    ).fetchone()
    conn.close()

    assert row is not None
    assert row[0] == "int-test-001"
    assert row[1] == "prompt.lifecycle.submitted"
