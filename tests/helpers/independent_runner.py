"""Give a test that closes a work order an independent runner, the way the harness does.

Rule ``tests-run-by-a-different-agent``: the close gates refuse a passing TEST-CHECK unless it
was run by a launched run that is not an author of the work order. A test that seeds a work
order's rows directly and then closes it has neither side, so it states them here -- through
the same two facts production uses, not a bypass:

- the AUTHOR is the ``trace.author_run`` stamped on the work order's ``task.completed`` events
  (here written as rows, exactly where the projection would land them);
- the RUNNER is ``DS_RUN_ID`` in the environment of the process that runs the gate.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

from core.verified_runs.run_id import RUN_ID_ENV

AUTHOR = "r-author"
VERIFIER = "r-verifier"


def record_authors(db_path: Path, work_order_id: str, *, author: str | None = AUTHOR) -> None:
    """One stamped ``task.completed`` event per task of the work order (``author=None``: unstamped)."""
    conn = sqlite3.connect(str(db_path))
    try:
        for (task_id,) in conn.execute(
            "SELECT task_id FROM business_tasks WHERE work_order_id = ?", (work_order_id,)
        ).fetchall():
            trace = {"author_run": author} if author else {}
            conn.execute(
                "INSERT INTO business_canonical_events"
                " (event_id, event_type, event_timestamp, trace, payload, work_order_id, task_id)"
                " VALUES (?, 'task.completed', '2026-01-01T00:00:00+00:00', ?, '{}', ?, ?)",
                (str(uuid.uuid4()), json.dumps(trace), work_order_id, task_id),
            )
        conn.commit()
    finally:
        conn.close()


def as_independent_verifier(monkeypatch, db_path: Path, work_order_id: str) -> str:
    """Record ``AUTHOR`` as the work order's author and run this process as ``VERIFIER``."""
    record_authors(db_path, work_order_id)
    monkeypatch.setenv(RUN_ID_ENV, VERIFIER)
    return VERIFIER
