"""WO-SPLIT-STUDIO-DB: event_writer module (split from studio_db.py).

WO-GF-PROJECTION-ENGINE: implementation moved to event_writer_{buffer,registry,sessions,lessons,
hooks}.py; this module re-exports the public functions plus the `.connection` names it imports
(tests patch `_db_path` against this module's path) so existing
`from core.event_store.event_writer import X` callers are unchanged.
"""

from __future__ import annotations

from .connection import (
    _CanonicalEventType,
    _NOW,
    _db_path,
    _db_transaction,
    _reraise_if_busy,
    _try_emit_canonical,
    _with_retry,
    get_connection,
    paths,
)
from .event_writer_buffer import import_buffer, insert_operational_snapshot, rolling_window_prune
from .event_writer_hooks import (
    clear_expired_sentinels,
    set_sentinel,
)
from .event_writer_lessons import (
    apply_lesson,
    promote_lesson,
    reject_lesson,
)
from .event_writer_registry import (
    clear_registry,
    upsert_gotcha,
    upsert_project,
)
from .event_writer_sessions import (
    run_session_end_analyzers,
)

__all__ = [
    "_CanonicalEventType",
    "_NOW",
    "_db_path",
    "_db_transaction",
    "_reraise_if_busy",
    "_try_emit_canonical",
    "_with_retry",
    "clear_expired_sentinels",
    "clear_registry",
    "get_connection",
    "import_buffer",
    "apply_lesson",
    "insert_operational_snapshot",
    "paths",
    "promote_lesson",
    "reject_lesson",
    "rolling_window_prune",
    "run_session_end_analyzers",
    "set_sentinel",
    "upsert_gotcha",
    "upsert_project",
]
