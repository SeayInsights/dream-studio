"""Fires-tests for `a-vocabulary-has-one-definition-per-domain`.

The existing vocabulary tests are green on a clean tree, which proves the copies agree today and
nothing about whether the check would notice a copy drifting. These plant the drift and watch the
real check refuse it:

- a writer (the milestone projection) that stores a status the vocabulary does not name, driven
  through the real agreement check in ``test_milestone_status_vocabulary``.
"""

from __future__ import annotations

import sqlite3

import pytest

from core.projections.milestone_projection import MilestoneProjection
from tests.unit import test_milestone_status_vocabulary as vocabulary_checks


def test_a_writer_that_stores_a_status_the_vocabulary_omits_is_refused(tmp_path, monkeypatch):
    """Plant the exact drift the rule records: ``completed`` where the column holds
    ``complete``. The agreement check is the real one, run over the real projection."""
    from core.config.sqlite_bootstrap import bootstrap_database

    def drifted_completed(self, conn, milestone_id, event_id, now):
        conn.execute(
            "UPDATE business_milestones SET status = 'completed', updated_at = ?,"
            " last_event_id = ? WHERE milestone_id = ?",
            (now, event_id, milestone_id),
        )
        return 1

    monkeypatch.setattr(MilestoneProjection, "_handle_completed", drifted_completed)

    db_path = tmp_path / "studio.db"
    bootstrap_database(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        with pytest.raises(AssertionError, match=r"projection writes \['completed'\]"):
            vocabulary_checks.test_the_copies_agree(conn)
    finally:
        conn.close()
