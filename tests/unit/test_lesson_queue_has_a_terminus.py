"""The lesson queue reaches an end state, and a mode exists to take it there.

Before this, ``promote_lesson`` was the last step the queue could take: it set a status and a
target and nothing ever edited a skill. Measured on the operator's authority 2026-09-18: 73
lessons, 40 draft, 21 promoted, 0 applied -- 21 rows marked as headed somewhere that nothing
could distinguish from rows that had arrived, so ``lesson_threshold`` kept re-escalating
skills whose lessons had already been read.

These drive the real review writers against a temporary authority. The draft rows are put in
by SQL on a bootstrapped database, so the columns are whatever that database actually has;
``insert_lesson``, which used to put them in, had no caller outside the tests and was removed
(DEF-75).
"""

from __future__ import annotations

import pytest

from core.event_store.event_reader import get_lessons
from core.event_store.connection import _connect
from core.event_store.event_writer_lessons import apply_lesson, promote_lesson


def insert_lesson(lesson_id, source, title, *, lesson=None, evidence=None, db_path):
    conn = _connect(db_path)
    conn.execute(
        "INSERT INTO raw_lessons (lesson_id, source, title, lesson, evidence, confidence,"
        " created_at) VALUES (?, ?, ?, ?, ?, 'medium', '2026-09-18T00:00:00+00:00')",
        (lesson_id, source, title, lesson, evidence),
    )
    conn.commit()
    conn.close()
    return True


@pytest.fixture
def authority(tmp_path):
    """A fresh authority holding one draft lesson."""
    db = tmp_path / "studio.db"
    assert insert_lesson(
        "L-TERMINUS",
        "debug",
        "a symptom worth remembering",
        lesson="check the encoding before trusting the exit code",
        evidence="observed twice",
        db_path=db,
    )
    return db


def _row(db, lesson_id="L-TERMINUS"):
    return next(r for r in get_lessons(db_path=db) if r["lesson_id"] == lesson_id)


def test_a_lesson_starts_as_a_draft(authority):
    assert _row(authority)["status"] == "draft"


def test_promote_does_not_claim_arrival(authority):
    """Promotion records intent. It is not evidence the skill text changed."""
    promote_lesson("L-TERMINUS", "ds-code-health:debug", db_path=authority)
    row = _row(authority)
    assert row["status"] == "promoted"
    assert row["status"] != "applied"


def test_apply_records_arrival_and_where_it_landed(authority):
    promote_lesson("L-TERMINUS", "ds-code-health:debug", db_path=authority)
    landed = "canonical/skills/code-health/modes/debug/gotchas.yml@abc1234"
    assert apply_lesson("L-TERMINUS", landed, db_path=authority)
    row = _row(authority)
    assert row["status"] == "applied"
    assert row["promoted_to"] == landed
    assert row["reviewed_at"]


def test_applied_lessons_are_filterable(authority):
    """The queue can tell a landed lesson from a pending one, which is the whole point."""
    assert insert_lesson("L-STILL-OPEN", "review", "not yet read", db_path=authority)
    promote_lesson("L-TERMINUS", "ds-code-health:debug", db_path=authority)
    apply_lesson("L-TERMINUS", "gotchas.yml@abc1234", db_path=authority)

    applied = get_lessons(status="applied", db_path=authority)
    drafts = get_lessons(status="draft", db_path=authority)
    assert [r["lesson_id"] for r in applied] == ["L-TERMINUS"]
    assert "L-STILL-OPEN" in [r["lesson_id"] for r in drafts]


def test_apply_is_reachable_from_the_cli():
    """The writer has a caller: `lesson_queue apply <id> --to <ref>`."""
    from interfaces.cli import lesson_queue

    parser = lesson_queue.build_parser()
    args = parser.parse_args(["apply", "L-1", "--to", "gotchas.yml@abc"])
    assert args.func is lesson_queue.cmd_apply
    assert args.to == "gotchas.yml@abc"
