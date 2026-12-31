"""event_writer hooks group: the raw_sentinels writers.

WO-GF-PROJECTION-ENGINE: split from ``core/event_store/event_writer.py``. The hook-execution and
skill-execution loggers that lived here had no caller outside the tests (DEF-75), so they and the
``system.hook.execution.logged`` / ``skill.executed`` events they alone emitted are gone.
"""

from __future__ import annotations
from pathlib import Path

from .connection import (
    _NOW,
    _db_transaction,
    _reraise_if_busy,
    _with_retry,
)


@_with_retry
def set_sentinel(
    sentinel_key: str,
    sentinel_type: str,
    *,
    expires_at: str | None = None,
    db_path: Path | None = None,
) -> bool:
    try:
        with _db_transaction(db_path) as c:
            c.execute(
                """INSERT OR REPLACE INTO raw_sentinels
                   (sentinel_key, sentinel_type, created_at, expires_at)
                   VALUES (?, ?, ?, ?)""",
                (sentinel_key, sentinel_type, _NOW(), expires_at),
            )
        return True
    except Exception as e:
        _reraise_if_busy(e)
        return False


@_with_retry
def clear_expired_sentinels(db_path: Path | None = None) -> int:
    try:
        with _db_transaction(db_path) as c:
            n = c.execute(
                "DELETE FROM raw_sentinels WHERE expires_at IS NOT NULL AND expires_at < ?",
                (_NOW(),),
            ).rowcount
        return n
    except Exception as e:
        _reraise_if_busy(e)
        return 0
