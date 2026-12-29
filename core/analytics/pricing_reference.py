"""The model-price reference table, in SQLite.

``token_model_pricing`` is reference data the analytics views join to turn token counts into
money. Its source is ``core.pricing.claude_models.CLAUDE_MODEL_PRICING``; this module keeps a copy
of it as a small SQLite table, ``analytics.db`` beside the analytics store, and the store reads
its rates back from there. The table, not a copy of the dict that rides along inside a generated
file for another engine, is what a join is built from.

``analytics.db`` is a SQLite file by name and by format. ``aggregate_metrics.db`` is a DuckDB
file; the two are never the same file, so nothing has to sniff a header to tell them apart.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from core.pricing.claude_models import CLAUDE_MODEL_PRICING

PRICING_DB_NAME = "analytics.db"

_DDL = (
    "CREATE TABLE IF NOT EXISTS token_model_pricing ("
    " model TEXT PRIMARY KEY, input_per_m REAL NOT NULL, output_per_m REAL NOT NULL,"
    " cache_write_per_m REAL NOT NULL, cache_read_per_m REAL NOT NULL)"
)

Rates = tuple[str, float, float, float, float]


def _published() -> list[Rates]:
    return [
        (
            model,
            float(p["input"]),
            float(p["output"]),
            float(p["cache_write"]),
            float(p["cache_read"]),
        )
        for model, p in CLAUDE_MODEL_PRICING.items()
    ]


def pricing_db_path(analytics_store: Path) -> Path:
    """The SQLite reference file that sits beside the analytics store at ``analytics_store``."""
    return analytics_store.parent / PRICING_DB_NAME


def read_pricing_rows(conn: sqlite3.Connection) -> list[Rates]:
    """Every row of the reference table, in the order the rates were published."""
    return [
        (str(m), float(i), float(o), float(w), float(r))
        for m, i, o, w, r in conn.execute(
            "SELECT model, input_per_m, output_per_m, cache_write_per_m, cache_read_per_m"
            " FROM token_model_pricing ORDER BY rowid"
        )
    ]


def seed_pricing_table(conn: sqlite3.Connection) -> None:
    """Make the reference table equal the published prices (one transaction, no write if equal)."""
    conn.execute(_DDL)
    published = _published()
    if read_pricing_rows(conn) == published:
        return
    with conn:
        conn.execute("DELETE FROM token_model_pricing")
        conn.executemany("INSERT INTO token_model_pricing VALUES (?, ?, ?, ?, ?)", published)
