"""The pricing table must carry rates for every model actually in use.

History — this has now failed twice, the same way both times:

  1. WO-COST-MODEL-RATES: claude-opus-4-8 shipped, was absent from
     CLAUDE_MODEL_PRICING, compute_cost logged "unknown model -> 0.0", and all
     Opus usage costed $0. Fixed by adding the model, and guarded by a test
     that pinned a hardcoded CURRENT_MODELS tuple.

  2. The 5-series rollover (opus-5 / sonnet-5 / fable-5). The hardcoded tuple
     still named the 4-series, so it still passed — while 99.2% of 65,590
     recorded token events priced at $0.00 for four months.

The lesson is that a hardcoded list of "current" models guards the models that
were current on the day it was written. It is a snapshot, not a policy. So the
guard below derives what to check from evidence instead:

  * test_models_with_recorded_usage_are_priced reads the model_ids that the
    event store has actually recorded and requires each to price. This is the
    guard that would have caught both regressions on the day they happened.
  * test_models_referenced_in_source_are_priced scans first-party source for
    model-id literals, so a fresh checkout with no telemetry is still covered.

Neither test needs editing when a new model ships.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest

from core.pricing.claude_models import (
    CLAUDE_MODEL_PRICING,
    UnknownModelPricing,
    _normalize_model_id,
    compute_cost,
)

REPO_ROOT = Path(__file__).parents[2]


def _is_priced(model: str) -> bool:
    """True when `model` has a rate in the table (date suffixes normalized).

    LIVES HERE, NOT IN THE PRICING MODULE. It was written there as a public
    helper and nothing in production ever called it -- `compute_cost` does its
    own lookup, and the dashboard-truth invariant does the same test in DuckDB
    SQL because it runs inside the query. A predicate only the tests ask for is
    the tests' own, and the reachability gate is right to refuse it upstream.
    """
    return bool(model) and _normalize_model_id(model) in CLAUDE_MODEL_PRICING


# A Claude model id: family + version. Deliberately narrower than "claude-*",
# which also matches adapter ids like "claude-code" and "claude-cli".
_MODEL_ID_RE = re.compile(
    r"\bclaude-(?:opus|sonnet|haiku|fable|mythos)-[0-9][0-9a-z-]*", re.IGNORECASE
)

# Ids that appear in source as deliberate negatives or historical references,
# and must NOT be required to price.
_NOT_REAL_MODELS = frozenset(
    {
        "claude-opus-4-5-20251101",  # Vertex @-separator doc example
    }
)


def _first_party_sources() -> list[Path]:
    """Repo source files that may name a model id, excluding test fixtures."""
    out: list[Path] = []
    for sub in ("core", "projections", "interfaces", "control", "config", "canonical"):
        root = REPO_ROOT / sub
        if not root.is_dir():
            continue
        for p in root.rglob("*.py"):
            if "worktrees" in p.parts or "__pycache__" in p.parts:
                continue
            out.append(p)
    return out


# --------------------------------------------------------------------------
# The evidence-derived guards. These are the ones that matter.
# --------------------------------------------------------------------------


# NO LIVE-EVENT-STORE TEST LIVES HERE, AND ONE USED TO. It asked the real authority
# for every model with recorded token usage and required each to be priced -- the
# regression that shipped twice. It could never once have run: tests/conftest.py
# redirects DREAM_STUDIO_DB_PATH to an empty per-session temp store before any test
# imports, so `db_path()` inside pytest resolves to a database with no token.consumed
# rows and the guard skipped itself every time. A skip is not a pass, but it reads like
# one in a green summary, which is the same look-away-and-it-agrees shape the pricing
# table's own silence had.
#
# The assertion was not dropped, it was moved to where it can see the data: the
# `token_models_are_priced` invariant in core/gates/dashboard_truth.py, which runs
# against the operator's real store as a gate rather than a unit test. Reaching around
# the conftest redirect to restore it here would put live operator state back inside a
# unit test, which the test-isolation gate exists to forbid.


def test_models_referenced_in_source_are_priced():
    """Any model id hardcoded in first-party source must have a rate.

    Covers a fresh checkout / CI, where there is no telemetry to derive from.
    """
    found: dict[str, list[str]] = {}
    for path in _first_party_sources():
        try:
            src = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for raw in _MODEL_ID_RE.findall(src):
            model = raw.lower()
            if model in _NOT_REAL_MODELS:
                continue
            found.setdefault(model, []).append(str(path.relative_to(REPO_ROOT)))

    assert found, "model-id scan found nothing — the regex has drifted"

    unpriced = {m: sorted(set(v)) for m, v in found.items() if not _is_priced(m)}
    assert not unpriced, (
        f"model ids are hardcoded in source but unpriced: {unpriced}. "
        "Either add the rate or stop naming the model."
    )


# --------------------------------------------------------------------------
# Behavioural contract of compute_cost itself.
# --------------------------------------------------------------------------


def test_unpriced_model_costs_zero_but_logs_an_error():
    """$0.00 for an unknown model is a wrong answer, so it must be loud."""
    with caplog_at_error() as caplog:
        cost = compute_cost("claude-not-a-real-model-9", 1_000_000, 1_000_000)
    assert cost == 0.0
    assert "unknown model" in caplog.text.lower()
    assert caplog.records and caplog.records[-1].levelno >= logging.ERROR, (
        "an unpriced model must log at ERROR — a WARNING for this went unread "
        "for four months while the cost panel reported 0.8% of reality"
    )


def test_strict_mode_raises_instead_of_under_reporting():
    """Callers that report money to a human opt into failing loudly."""
    with pytest.raises(UnknownModelPricing):
        compute_cost("claude-not-a-real-model-9", 1000, 1000, strict=True)
    # A priced model is unaffected by strict.
    assert compute_cost("claude-opus-5", 1_000_000, 0, strict=True) == 5.0


def test_date_suffixes_normalize_to_the_base_rate():
    assert compute_cost("claude-opus-5-20260401", 1_000_000, 0) == 5.0
    assert compute_cost("claude-haiku-4-5-20251001", 1_000_000, 0) == 1.0


def test_opus_4_8_still_priced():
    """Direct regression guard for WO-COST-MODEL-RATES."""
    assert "claude-opus-4-8" in CLAUDE_MODEL_PRICING
    assert compute_cost("claude-opus-4-8", 1_000_000, 1_000_000) == 30.0


def test_cache_read_is_not_derived_from_input():
    """Fable 5.1 prices cache reads below the usual 0.1x — it is published, not derived."""
    fable = CLAUDE_MODEL_PRICING["claude-fable-5-1"]
    assert fable["cache_read"] == 0.25
    assert (
        fable["cache_read"] != fable["input"] * 0.1
    ), "cache_read must come from the published rate card, not from a ratio"


def test_every_entry_has_all_four_rates():
    required = {"input", "output", "cache_write", "cache_read"}
    for model, rates in CLAUDE_MODEL_PRICING.items():
        assert required <= set(rates), f"{model} is missing {required - set(rates)}"
        for key, value in rates.items():
            assert isinstance(value, (int, float)) and value > 0, f"{model}.{key} = {value!r}"


def test_normalizer_leaves_undated_ids_alone():
    assert _normalize_model_id("claude-sonnet-5") == "claude-sonnet-5"
    assert _normalize_model_id("  CLAUDE-OPUS-5  ") == "claude-opus-5"


# Small helper so the ERROR-level assertion reads cleanly above.
def caplog_at_error():
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        handler = _ListHandler()
        logger = logging.getLogger("core.pricing.claude_models")
        prev_level, prev_prop = logger.level, logger.propagate
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        try:
            yield handler
        finally:
            logger.removeHandler(handler)
            logger.setLevel(prev_level)
            logger.propagate = prev_prop

    return _ctx()


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def text(self) -> str:
        return "\n".join(r.getMessage() for r in self.records)


# --------------------------------------------------------------------------
# The price table the analytics views join to is a SQLite table, read back.
# --------------------------------------------------------------------------

_TOKEN_EVENTS = [
    # event_id, model_id (column), payload model, input, output, cache write, cache read
    ("e1", "claude-opus-5", None, 1_000_000, 2_000_000, 300_000, 400_000),
    ("e2", None, "claude-haiku-4-5-20251001", 123, 456, 7, 8),
    ("e3", None, "  CLAUDE-SONNET-5  ", 999, 1, 0, 5),
    ("e4", "claude-fable-5-1", None, 10, 10, 10, 10),
    ("e5", "model-nobody-prices", None, 5, 5, 5, 5),
]


def _store_with_token_events(path):
    """A DuckDB analytics store at ``path`` holding ``_TOKEN_EVENTS`` as ``events_fact`` rows."""
    import json

    from core.analytics.duckdb_store import connect_analytics, ensure_analytics_schema

    conn = connect_analytics(path, read_only=False)
    ensure_analytics_schema(conn)
    for event_id, model, payload_model, inp, out, cw, cr in _TOKEN_EVENTS:
        payload = {"cache_creation_input_tokens": cw, "cache_read_input_tokens": cr}
        if payload_model:
            payload["model"] = payload_model
        conn.execute(
            "INSERT INTO events_fact (event_id, source, event_type, event_timestamp, model_id,"
            " input_tokens, output_tokens, payload) VALUES (?, 'ai', 'token.consumed',"
            " '2026-03-01T00:00:00Z', ?, ?, ?, ?)",
            [event_id, model, inp, out, json.dumps(payload)],
        )
    return conn


def _costs(conn):
    return dict(
        conn.execute("SELECT token_usage_id, estimated_cost FROM token_usage_records").fetchall()
    )


def test_pricing_rows_are_read_from_sqlite(tmp_path, monkeypatch):
    """DuckDB's ``token_model_pricing`` holds the rows of the SQLite reference table, and the
    ``token_usage_records`` join prices from them exactly as ``compute_cost`` does."""
    import sqlite3
    from contextlib import closing

    from core.analytics import pricing_reference

    # 1. The reference table is a SQLite file beside the store, holding the published prices,
    #    and the DuckDB table is a copy of its rows.
    store = tmp_path / "published" / "aggregate_metrics.db"
    conn = _store_with_token_events(store)
    reference = store.parent / pricing_reference.PRICING_DB_NAME
    assert reference.read_bytes()[:15] == b"SQLite format 3"
    with closing(sqlite3.connect(reference)) as sq:
        sqlite_rows = pricing_reference.read_pricing_rows(sq)
    published = [
        (m, p["input"], p["output"], p["cache_write"], p["cache_read"])
        for m, p in CLAUDE_MODEL_PRICING.items()
    ]
    assert sqlite_rows == published
    duck_rows = conn.execute(
        "SELECT model, input_per_m, output_per_m, cache_write_per_m, cache_read_per_m"
        " FROM token_model_pricing"
    ).fetchall()
    assert sorted(duck_rows) == sorted(published)

    # 2. The join prices every spelling of a model the way compute_cost does (the date suffix,
    #    case and padding are normalised; a model with no rate has no cost, not a zero cost).
    costs = _costs(conn)
    for event_id, model, payload_model, inp, out, cw, cr in _TOKEN_EVENTS:
        name = model or payload_model
        if _normalize_model_id(name) in CLAUDE_MODEL_PRICING:
            assert costs[event_id] == pytest.approx(compute_cost(name, inp, out, cw, cr), rel=1e-12)
        else:
            assert costs[event_id] is None
    assert sum(1 for c in costs.values() if c is not None) == 4
    conn.close()

    # 3. The rates come FROM the SQLite table: rewrite it (and stop the seeding that would
    #    restore the published ones) and the store follows the table, not the dict.
    def seed_other_rates(sq):
        sq.execute(
            "CREATE TABLE IF NOT EXISTS token_model_pricing (model TEXT PRIMARY KEY,"
            " input_per_m REAL NOT NULL, output_per_m REAL NOT NULL,"
            " cache_write_per_m REAL NOT NULL, cache_read_per_m REAL NOT NULL)"
        )
        with sq:
            sq.execute("DELETE FROM token_model_pricing")
            sq.execute("INSERT INTO token_model_pricing VALUES ('claude-opus-5', 1, 2, 3, 4)")

    monkeypatch.setattr(pricing_reference, "seed_pricing_table", seed_other_rates)
    conn = _store_with_token_events(tmp_path / "rewritten" / "aggregate_metrics.db")
    assert conn.execute("SELECT * FROM token_model_pricing").fetchall() == [
        ("claude-opus-5", 1.0, 2.0, 3.0, 4.0)
    ]
    costs = _costs(conn)
    assert costs["e1"] == pytest.approx(
        (1_000_000 * 1 + 2_000_000 * 2 + 300_000 * 3 + 400_000 * 4) / 1e6
    )
    assert costs["e4"] is None  # priced in the dict, absent from the table
    conn.close()


def test_the_reference_table_is_brought_back_to_the_published_prices(tmp_path):
    """A stale or edited reference table is corrected on the next ensure, in place."""
    import sqlite3
    from contextlib import closing

    from core.analytics import pricing_reference

    store = tmp_path / "aggregate_metrics.db"
    _store_with_token_events(store).close()
    reference = tmp_path / pricing_reference.PRICING_DB_NAME
    with closing(sqlite3.connect(reference)) as sq, sq:
        sq.execute("UPDATE token_model_pricing SET input_per_m = 99 WHERE model = 'claude-opus-5'")
        sq.execute("DELETE FROM token_model_pricing WHERE model = 'claude-haiku-4-5'")
    from core.analytics.duckdb_store import connect_analytics, ensure_analytics_schema

    conn = connect_analytics(store, read_only=False)
    ensure_analytics_schema(conn)
    rates = dict(conn.execute("SELECT model, input_per_m FROM token_model_pricing").fetchall())
    conn.close()
    assert rates["claude-opus-5"] == CLAUDE_MODEL_PRICING["claude-opus-5"]["input"]
    assert rates["claude-haiku-4-5"] == CLAUDE_MODEL_PRICING["claude-haiku-4-5"]["input"]
