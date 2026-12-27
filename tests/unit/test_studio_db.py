"""Unit tests for core/event_store/studio_db.py."""

from __future__ import annotations
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest  # noqa: E402

from core.event_store.studio_db import (  # noqa: E402
    _connect,
    last_run,
    run_count,
    import_buffer,
    get_skill_summaries,
    rolling_window_prune,
)

pytestmark = pytest.mark.runtime_reliability


# ── 1. Schema creates all tables and the view ─────────────────────────────────


def test_schema_creates_all_tables(tmp_path):
    db = tmp_path / "test.db"
    conn = _connect(db)
    rows = conn.execute(
        "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view')"
    ).fetchall()
    conn.close()

    names = {r["name"] for r in rows}
    expected_tables = {
        # raw_workflow_runs / raw_workflow_nodes: dropped migration 141 (WO
        # 9f47a1a0) — write-orphaned since 2026-05-18; see
        # test_last_run_and_run_count_read_canonical_workflow_completed_events
        # for the replacement ai_canonical_events-backed read path.
        "raw_skill_telemetry",
        # cor_skill_corrections: dropped migration 131
        # sum_skill_summary: dropped migration 140 (derived; see get_skill_summaries)
        "log_batch_imports",
    }
    assert expected_tables <= names, f"Missing tables: {expected_tables - names}"
    assert "effective_skill_runs" in names, "View effective_skill_runs not found"


# ── 2. last_run / run_count read workflow.completed canonical events ─────────


def test_last_run_and_run_count_read_canonical_workflow_completed_events(tmp_path):
    """WO 9f47a1a0: archive_workflow() + raw_workflow_runs/raw_workflow_nodes
    dropped (migration 141, write-orphaned since 2026-05-18). last_run()/
    run_count() now derive from workflow.completed canonical events in
    ai_canonical_events (payload.workflow) — the same shape
    control/execution/workflow/state.py emits via the spool."""
    db = tmp_path / "test.db"
    conn = _connect(db)
    payload = json.dumps(
        {
            "run_key": "hotfix-123",
            "workflow": "hotfix",
            "yaml_path": "/tmp/hotfix.yaml",
            "status": "completed",
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": "2026-01-01T00:05:00+00:00",
            "duration_ms": 300000,
            "node_count": 1,
            "nodes_done": 1,
        }
    )
    conn.execute(
        """INSERT INTO ai_canonical_events
           (event_id, event_type, event_timestamp, trace, payload, workflow_id)
           VALUES (?, 'workflow.completed', ?, '{}', ?, ?)""",
        ("evt-hotfix-1", "2026-01-01T00:05:00+00:00", payload, "hotfix"),
    )
    conn.commit()
    conn.close()

    row = last_run("hotfix", db_path=db)
    assert row is not None
    assert row["status"] == "completed"
    assert run_count("hotfix", db_path=db) == 1


# ── 3. last_run returns None for absent workflow ───────────────────────────────


def test_last_run_returns_none_when_absent(tmp_path):
    db = tmp_path / "test.db"
    result = last_run("nonexistent", db_path=db)
    assert result is None


# ── 4. import_buffer is idempotent (same file → second import returns 0) ──────


def test_import_buffer_idempotent(tmp_path):
    db = tmp_path / "test.db"
    buf = tmp_path / "buf.jsonl"
    lines = [
        '{"skill_name": "build", "success": 1, "invoked_at": "2026-01-01T00:00:00+00:00"}',
        '{"skill_name": "plan",  "success": 1, "invoked_at": "2026-01-01T00:00:01+00:00"}',
        '{"skill_name": "think", "success": 0, "invoked_at": "2026-01-01T00:00:02+00:00"}',
    ]
    buf.write_text("\n".join(lines), encoding="utf-8")

    first = import_buffer(buf, db_path=db)
    assert first == 3, f"Expected 3 rows on first import, got {first}"

    second = import_buffer(buf, db_path=db)
    assert second == 0, f"Expected 0 rows on second import (idempotent), got {second}"

    conn = _connect(db)
    count = conn.execute("SELECT COUNT(*) FROM raw_skill_telemetry").fetchone()[0]
    conn.close()
    assert count == 3, f"Expected 3 rows in raw_skill_telemetry, got {count}"


# ── 5. import_buffer logs exactly one batch row ───────────────────────────────


def test_import_buffer_batch_logged(tmp_path):
    db = tmp_path / "test.db"
    buf = tmp_path / "buf.jsonl"
    lines = [
        '{"skill_name": "build", "success": 1, "invoked_at": "2026-01-01T00:00:00+00:00"}',
        '{"skill_name": "plan",  "success": 1, "invoked_at": "2026-01-01T00:00:01+00:00"}',
    ]
    buf.write_text("\n".join(lines), encoding="utf-8")
    import_buffer(buf, db_path=db)

    conn = _connect(db)
    batch_rows = conn.execute("SELECT * FROM log_batch_imports").fetchall()
    conn.close()

    assert len(batch_rows) == 1, f"Expected 1 batch log row, got {len(batch_rows)}"
    assert batch_rows[0]["row_count"] == 2


# ── 7. get_skill_summaries computes live from raw_skill_telemetry ─────────────


def test_get_skill_summaries_computes_live(tmp_path):
    db = tmp_path / "test.db"
    buf = tmp_path / "buf.jsonl"
    # Insert 5 rows for 'build' (all success=1) via import_buffer
    lines = [
        json.dumps(
            {
                "skill_name": "build",
                "success": 1,
                "invoked_at": f"2026-01-01T00:00:0{i}+00:00",
            }
        )
        for i in range(5)
    ]
    buf.write_text("\n".join(lines), encoding="utf-8")
    import_buffer(buf, db_path=db)

    rows = get_skill_summaries(db_path=db)
    row = next((r for r in rows if r["skill_name"] == "build"), None)
    assert row is not None, "Expected a summary row for 'build'"
    assert row["times_used"] == 5
    assert abs(row["success_rate"] - 1.0) < 1e-9

    # Importing more telemetry for the same skill changes the live computation
    # on the very next call — there is no cached state that can go stale.
    buf2 = tmp_path / "buf2.jsonl"
    buf2.write_text(
        json.dumps({"skill_name": "build", "success": 0, "invoked_at": "2026-01-02T00:00:00+00:00"})
        + "\n",
        encoding="utf-8",
    )
    import_buffer(buf2, db_path=db)

    rows2 = get_skill_summaries(db_path=db)
    row2 = next((r for r in rows2 if r["skill_name"] == "build"), None)
    assert row2 is not None
    assert (
        row2["times_used"] == 6
    ), f"Expected times_used=6 after new import, got {row2['times_used']}"


# ── 8. Graceful degradation on bad DB path ────────────────────────────────────


def test_graceful_on_bad_db_path(tmp_path):
    # Create a file where a directory would need to be — parent can't be created
    blocker = tmp_path / "blocker.txt"
    blocker.write_text("not a directory")
    bad = blocker / "test.db"

    assert last_run("x", db_path=bad) is None
    assert run_count("x", db_path=bad) == 0
    assert import_buffer(tmp_path / "nonexistent.jsonl", db_path=bad) == 0
    assert rolling_window_prune(db_path=bad) == 0
