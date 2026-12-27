"""SQLite-first shared intelligence authority records.

These helpers deliberately write to an injected SQLite connection. They do not
open the operator's live DB by themselves, which keeps tests and future
rehearsals bounded to explicit temp or approved runtime connections.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

REQUIRED_SHARED_INTELLIGENCE_TABLES: frozenset[str] = frozenset()


def require_shared_intelligence_tables(conn: sqlite3.Connection) -> None:
    """No-op: legacy shared_intelligence tables were dropped in migration 163."""
    return None


def build_adapter_context_packet(
    conn: sqlite3.Connection,
    *,
    adapter_id: str,
    project_id: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Build an adapter-neutral context packet."""

    return {
        "packet_schema": "dream_studio.shared_context.v1",
        "adapter": {
            "adapter_id": adapter_id,
            "adapter_type": adapter_id,
            "adapter_name": adapter_id,
            "authority_role": "projection",
            "owns_source_of_truth": 0,
        },
        "project_id": project_id,
        "source_authority": "sqlite",
        "model_private_memory_required": False,
    }


# _select_records / _table_has_column / _int_bool: removed migration 147
# (WO-SCHEMALEAN) — only record_capability_route (removed) used them.


def _json(value: Any, default: Any) -> str:
    if value is None:
        value = default
    return json.dumps(value, sort_keys=True)
