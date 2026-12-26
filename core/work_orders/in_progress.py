"""Read-only lookups for what is running in the authority right now.

Token attribution charges spend to a work order and, when it can, a task. Both answers come
from the authority and must never cost the caller an event: an unreadable authority returns
None or an empty list, because a dimension nobody could resolve is not an error worth failing
an emission over.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path


def _read_only(db_path: Path | None) -> sqlite3.Connection | None:
    """A read-only connection to the authority, or None when it is absent or unreadable."""
    from core.config.database import _default_db_path, connect_existing

    path = db_path or _default_db_path()
    if not path.is_file():
        return None
    try:
        return connect_existing(path, read_only=True, timeout=2.0)
    except sqlite3.Error:
        return None


def in_progress_work_order_id(project_id: str, *, db_path: Path | None = None) -> str | None:
    """The id of the project's in-progress work order, or None.

    With several in progress this is the most recently started one: a recency guess, not a
    measurement, which is why it names a work order and no finer. Tasks roll up to it.
    """
    if not project_id:
        return None
    conn = _read_only(db_path)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT work_order_id FROM business_work_orders"
            " WHERE project_id = ? AND status = 'in_progress'"
            " ORDER BY started_at DESC LIMIT 1",
            (project_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return str(row[0]) if row else None


def in_progress_task_ids(work_order_id: str, *, db_path: Path | None = None) -> list[str]:
    """Every task the work order currently claims to be running.

    The list, not a pick: several tasks may be in progress at once, so choosing among them
    here would hand a caller a guess wearing the shape of a measurement. For token attribution
    an ambiguous answer means "the work order, and no further".
    """
    if not work_order_id:
        return []
    conn = _read_only(db_path)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT task_id FROM business_tasks WHERE work_order_id = ? AND status = 'in_progress'",
            (work_order_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [str(row[0]) for row in rows]
