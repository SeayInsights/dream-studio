"""DuckDB's progress bar must never be on for a connection DS opens.

The bar prints to the stdout handle DuckDB cached. In a process that has closed or
redirected stdout, that handle number is reused by the next file opened, so on
Windows the bar's bytes were found inside ``studio.db`` and its WAL (found by the
Rust door parity harness, where a slow derive step made the database "malformed").
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import core.analytics.duckdb_store as store
from core.analytics.duckdb_store import connect_analytics

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _bar_on_by_default(monkeypatch):
    """DuckDB's default depends on the process (on in an interactive terminal, off
    under pytest), so a test that only reads the default would pass without the fix.
    Open every connection with the bar on, as a user at a terminal gets it."""
    real = store.duckdb.connect

    def connect(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.execute("SET enable_progress_bar = true")
        return conn

    monkeypatch.setattr(store.duckdb, "connect", connect)


def _bar_enabled(conn) -> bool:
    return bool(conn.execute("SELECT current_setting('enable_progress_bar')").fetchone()[0])


def test_a_writable_connection_has_no_progress_bar(tmp_path):
    conn = connect_analytics(tmp_path / "aggregate_metrics.db", read_only=False)
    try:
        assert _bar_enabled(conn) is False
    finally:
        conn.close()


def test_a_read_only_connection_has_no_progress_bar(tmp_path):
    db = tmp_path / "aggregate_metrics.db"
    connect_analytics(db, read_only=False).close()
    conn = connect_analytics(db, read_only=True)
    try:
        assert _bar_enabled(conn) is False
    finally:
        conn.close()


def test_every_duckdb_connection_in_the_product_goes_through_connect_analytics():
    """A second ``duckdb.connect`` outside the store would not get the setting."""
    offenders = []
    for root in ("core", "interfaces", "runtime", "emitters", "hooks"):
        base = REPO / root
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            if path.name == "duckdb_store.py":
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if re.search(r"\bduckdb\s*\.\s*connect\s*\(", text):
                offenders.append(path.relative_to(REPO).as_posix())
    assert offenders == []


def test_python_embedded_in_the_rust_tests_opens_duckdb_through_the_store():
    """The Rust parity tests run Python that talks to DuckDB; they must not bypass the setting.

    A bare ``duckdb.connect`` there once let a progress-bar "100%" reach stdout,
    which the Rust test parsed as JSON, so it failed only under load.
    """
    offenders = []
    for path in (REPO / "rust").rglob("*"):
        if path.suffix not in {".rs", ".py"} or "target" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if re.search(r"\bduckdb\s*\.\s*connect\s*\(", text):
            offenders.append(path.relative_to(REPO).as_posix())
    assert offenders == []
