"""WO-Y: findings event-spine correctness (security_events spine).

findings_current_status (the materialized projection FindingsProjection used
to fold security_events into) was dropped in migration 140 (WO dff23cb0) —
pure derived state duplicating its source. current_status is now derived at
read time via core.findings.current_status.FINDINGS_CURRENT_STATUS_SQL.

Covers:
- FINDINGS_CURRENT_STATUS_SQL derives an open finding correctly
- FINDINGS_CURRENT_STATUS_SQL is idempotent/stable across repeated queries
  (no persisted state to duplicate — every call recomputes from security_events)
- FINDINGS_CURRENT_STATUS_SQL applies status-change events to current_status
- FINDINGS_CURRENT_STATUS_SQL degrades gracefully when security_events is missing
- Migrations 111 / 112 DDL assertions
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, UTC

import pytest

pytestmark = pytest.mark.runtime_reliability

# WO-SQUASH-BASELINE (5fd84891, 2026-07-04): migrations 111/112 were collapsed
# into 142_lean_baseline.sql. security_events and readiness_events (the tables
# this file's fixtures need) are still live KEEP tables in the baseline;
# findings_current_status is not (dropped by migration 140, folded into the
# squash). The fixtures below now apply the full baseline via run_migrations()
# instead of hand-executing a specific deleted migration file's DDL text --
# simpler and correct regardless of which migration originally created a table.


@pytest.fixture()
def mem_conn():
    """In-memory SQLite with the security-events spine schema for projection-level tests."""
    from core.config.sqlite_bootstrap import run_migrations

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    run_migrations(conn, apply_unreleased=True)
    yield conn
    conn.close()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


# ── FINDINGS_CURRENT_STATUS_SQL (read-time derivation, migration 140) ─────────


def _current_status_row(conn: sqlite3.Connection, finding_id: str) -> sqlite3.Row | None:
    from core.findings.current_status import FINDINGS_CURRENT_STATUS_SQL

    return conn.execute(
        f"SELECT * FROM ({FINDINGS_CURRENT_STATUS_SQL}) WHERE finding_id = ?",
        (finding_id,),
    ).fetchone()


def test_derivation_computes_open_finding(mem_conn):
    eid = str(uuid.uuid4())
    mem_conn.execute(
        """INSERT INTO security_events
           (event_id, event_kind, project_id, severity, title,
            file_path, line_number, scanner_type, created_at)
           VALUES (?, 'finding.recorded', ?, ?, ?, ?, ?, ?, ?)""",
        (eid, "proj-fold-1", "critical", "SQL injection", "db.py", 10, "semgrep", _now()),
    )
    mem_conn.commit()

    row = _current_status_row(mem_conn, eid)

    assert row is not None
    assert row["current_status"] == "open"
    assert row["severity"] == "critical"
    assert row["project_id"] == "proj-fold-1"


def test_derivation_is_stable_across_repeated_queries(mem_conn):
    eid = str(uuid.uuid4())
    mem_conn.execute(
        """INSERT INTO security_events
           (event_id, event_kind, project_id, severity, title, created_at)
           VALUES (?, 'finding.recorded', ?, 'low', 'Info leak', ?)""",
        (eid, "proj-idemp", _now()),
    )
    mem_conn.commit()

    first = _current_status_row(mem_conn, eid)
    second = _current_status_row(mem_conn, eid)

    assert dict(first) == dict(second)


def test_derivation_applies_status_change(mem_conn):
    fid = str(uuid.uuid4())
    sid = str(uuid.uuid4())
    now = _now()

    mem_conn.execute(
        """INSERT INTO security_events
           (event_id, event_kind, project_id, severity, title, created_at)
           VALUES (?, 'finding.recorded', 'proj-sc', 'medium', 'XSS', ?)""",
        (fid, now),
    )
    mem_conn.execute(
        """INSERT INTO security_events
           (event_id, parent_event_id, event_kind, project_id, body, created_at)
           VALUES (?, ?, 'finding.status_changed', 'proj-sc', 'resolved: fixed in PR #9', ?)""",
        (sid, fid, _now()),
    )
    mem_conn.commit()

    row = _current_status_row(mem_conn, fid)
    assert row["current_status"] == "resolved"
    assert row["last_status_event_id"] == sid


def test_derivation_returns_nothing_when_security_events_missing():
    from core.findings.current_status import FINDINGS_CURRENT_STATUS_SQL

    empty_conn = sqlite3.connect(":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError):
            empty_conn.execute(f"SELECT * FROM ({FINDINGS_CURRENT_STATUS_SQL})").fetchall()
    finally:
        empty_conn.close()


# ── Fresh-schema DDL assertions ─────────────────────────────────────────────────
# WO-SQUASH-BASELINE (5fd84891, 2026-07-04): migrations 111 (created
# security_events/readiness_events/findings_current_status) and 112 (retired
# the sec_sarif_findings/sec_cve_matches/sec_manual_reviews cluster) were
# collapsed into 142_lean_baseline.sql. findings_current_status was itself
# later dropped (migration 140); its DDL-content assertion is removed rather
# than adapted since the table has no live schema to check. The remaining
# assertions are rewritten against the live fresh-chain schema (ground truth
# that survives regardless of which now-deleted migration file originally
# introduced or retired an object) instead of grepping specific migration
# file text.


def test_fresh_schema_has_security_and_readiness_events_tables(mem_conn):
    for table in ("security_events", "readiness_events"):
        row = mem_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (table,)
        ).fetchone()
        assert row is not None, f"{table} missing from the fresh baseline schema"


def test_security_events_has_required_columns(mem_conn):
    cols = {row["name"] for row in mem_conn.execute("PRAGMA table_info(security_events)")}
    for col in (
        "event_id",
        "parent_event_id",
        "event_kind",
        "severity",
        "vuln_class",
        "created_at",
    ):
        assert col in cols, f"security_events missing column {col}"


def test_findings_current_status_dropped_and_retired_cluster_absent(mem_conn):
    """findings_current_status (migration 140) and the sec_sarif_findings/
    sec_cve_matches/sec_manual_reviews cluster (migration 112) must not exist
    in the fresh baseline schema; vw_security_summary must still exist,
    rebuilt to read security_events directly (migration 140)."""
    for table in (
        "findings_current_status",
        "sec_sarif_findings",
        "sec_cve_matches",
        "sec_manual_reviews",
    ):
        row = mem_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (table,)
        ).fetchone()
        assert row is None, f"{table} should not exist in the fresh baseline schema"

    view_row = mem_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='view' AND name = 'vw_security_summary'"
    ).fetchone()
    assert view_row is not None, "vw_security_summary should survive in the fresh baseline schema"
