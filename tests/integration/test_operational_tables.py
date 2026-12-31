"""Integration tests for operational table CRUD functions (T013).

``insert_session``, ``end_session``, ``insert_lesson`` and ``update_project_stats`` had no caller
outside the tests and were removed (DEF-75); the readers and the lesson review writers are still
tested, with rows put in by SQL.
"""

from __future__ import annotations
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.event_store.studio_db import (  # noqa: E402
    _connect,
    upsert_project,
    get_project,
    list_projects,
    get_session,
    get_latest_session,
    get_lessons,
    promote_lesson,
    get_pending_lessons,
    set_sentinel,
    has_sentinel,
    clear_expired_sentinels,
)


def insert_session(session_id, project_id, *, topic=None, db_path):
    conn = _connect(db_path)
    conn.execute(
        "INSERT INTO raw_sessions (session_id, project_id, topic, started_at) VALUES (?, ?, ?, ?)",
        (session_id, project_id, topic, datetime.now(UTC).isoformat()),
    )
    conn.commit()
    conn.close()
    return True


def insert_lesson(lesson_id, source, title, *, what_happened=None, lesson=None, db_path):
    conn = _connect(db_path)
    conn.execute(
        "INSERT INTO raw_lessons (lesson_id, source, title, what_happened, lesson, confidence,"
        " created_at) VALUES (?, ?, ?, ?, ?, 'medium', ?)",
        (lesson_id, source, title, what_happened, lesson, datetime.now(UTC).isoformat()),
    )
    conn.commit()
    conn.close()
    return True


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "test.db"
    _connect(p).close()
    return p


# ── reg_projects ───────────────────────────────────────────────────────────


class TestProjects:
    def test_upsert_and_get(self, db):
        assert upsert_project("proj-1", "/home/user/proj", project_name="My Project", db_path=db)
        p = get_project("proj-1", db_path=db)
        assert p is not None
        assert p["project_path"] == "/home/user/proj"
        assert p["project_name"] == "My Project"
        assert p["total_sessions"] == 0

    def test_upsert_preserves_existing_fields(self, db):
        upsert_project("proj-1", "/path", project_name="Name", project_type="python", db_path=db)
        upsert_project("proj-1", "/path/new", db_path=db)
        p = get_project("proj-1", db_path=db)
        assert p["project_path"] == "/path/new"
        assert p["project_name"] == "Name"
        assert p["project_type"] == "python"

    def test_list_projects(self, db):
        upsert_project("a", "/a", db_path=db)
        upsert_project("b", "/b", db_path=db)
        projects = list_projects(db_path=db)
        assert len(projects) == 2

    def test_get_nonexistent(self, db):
        assert get_project("nope", db_path=db) is None


# ── raw_sessions ───────────────────────────────────────────────────────────


class TestSessions:
    def _seed_project(self, db):
        upsert_project("proj-1", "/path", db_path=db)

    def test_insert_and_get(self, db):
        self._seed_project(db)
        assert insert_session("s1", "proj-1", topic="feature build", db_path=db)
        s = get_session("s1", db_path=db)
        assert s is not None
        assert s["project_id"] == "proj-1"
        assert s["topic"] == "feature build"
        assert s["handoff_consumed"] == 0

    def test_latest_session(self, db):
        self._seed_project(db)
        insert_session("s1", "proj-1", topic="first", db_path=db)
        insert_session("s2", "proj-1", topic="second", db_path=db)
        latest = get_latest_session("proj-1", db_path=db)
        assert latest["session_id"] == "s2"

    def test_get_nonexistent(self, db):
        assert get_session("nope", db_path=db) is None


# ── raw_lessons ────────────────────────────────────────────────────────────


class TestLessons:
    def test_insert_and_query(self, db):
        assert insert_lesson(
            "L001",
            "build",
            "SQL splitter needs depth tracking",
            what_happened="Trigger blocks failed",
            lesson="Use regex depth for BEGIN/END",
            db_path=db,
        )
        lessons = get_lessons(source="build", db_path=db)
        assert len(lessons) == 1
        assert lessons[0]["title"] == "SQL splitter needs depth tracking"

    def test_promote_lifecycle(self, db):
        insert_lesson("L001", "build", "Test lesson", db_path=db)
        pending = get_pending_lessons(db_path=db)
        assert len(pending) == 1
        promote_lesson("L001", "gotcha:parallel-same-file", db_path=db)
        pending = get_pending_lessons(db_path=db)
        assert len(pending) == 0
        lessons = get_lessons(status="promoted", db_path=db)
        assert len(lessons) == 1
        assert lessons[0]["promoted_to"] == "gotcha:parallel-same-file"

    def test_filter_by_status(self, db):
        insert_lesson("L001", "build", "Draft", db_path=db)
        insert_lesson("L002", "debug", "Another", db_path=db)
        promote_lesson("L002", "memory", db_path=db)
        drafts = get_lessons(status="draft", db_path=db)
        assert len(drafts) == 1
        assert drafts[0]["lesson_id"] == "L001"


# ── raw_sentinels ──────────────────────────────────────────────────────────


class TestSentinels:
    def test_set_and_check(self, db):
        assert set_sentinel("handoff-done-2026-05-01", "handoff-done", db_path=db)
        assert has_sentinel("handoff-done-2026-05-01", db_path=db)

    def test_missing_sentinel(self, db):
        assert not has_sentinel("nonexistent", db_path=db)

    def test_expired_sentinel(self, db):
        set_sentinel("old-key", "harden-nudge", expires_at="2020-01-01T00:00:00+00:00", db_path=db)
        assert not has_sentinel("old-key", db_path=db)

    def test_future_sentinel(self, db):
        set_sentinel(
            "future-key", "harden-nudge", expires_at="2099-01-01T00:00:00+00:00", db_path=db
        )
        assert has_sentinel("future-key", db_path=db)

    def test_clear_expired(self, db):
        set_sentinel("expired", "test", expires_at="2020-01-01T00:00:00+00:00", db_path=db)
        set_sentinel("valid", "test", db_path=db)
        cleared = clear_expired_sentinels(db_path=db)
        assert cleared == 1
        assert not has_sentinel("expired", db_path=db)
        assert has_sentinel("valid", db_path=db)

    def test_replace_sentinel(self, db):
        set_sentinel("key", "type-a", db_path=db)
        set_sentinel("key", "type-b", db_path=db)
        c = _connect(db)
        r = c.execute("SELECT sentinel_type FROM raw_sentinels WHERE sentinel_key='key'").fetchone()
        c.close()
        assert r["sentinel_type"] == "type-b"


# raw_token_usage / insert_token_usage / get_token_summary removed: the table
# was dropped in migration 138 (WO 468ce225) — superseded by canonical
# token.consumed events and the DuckDB aggregate_metrics.db
# token_usage_records view.
