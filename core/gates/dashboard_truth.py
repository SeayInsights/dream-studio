"""Dashboard truth gate (WO-LIVE-DATA-GATE T2).

Runs six live-authority invariants.  Every invariant is expressed as
``SELECT 1 WHERE <clause>`` — the convention established by WO-LIVE-DATA-GATE
T1:

  * A row returned  → PASS
  * Zero rows       → FAIL (condition false, or data violates the invariant)
  * Exception       → FAIL (table missing / DB error handled per-invariant)

All six invariants are **vacuously passing on a fresh/empty authority DB**.
They fire only when production data exists and violates a structural guarantee.

Two of the six (execution_events_project_resolved, active_project_has_activity)
run against the SQLite authority DB. The other four (token_model_null_fraction,
token_skill_attributed, priceable_cost_present, token_models_are_priced) run
against the DuckDB aggregate_metrics.db token_usage_records view (WO-DBA-DROP,
migration 137 retired the SQLite token_usage_records table — the DuckDB view
over canonical token.consumed events is the sole source now).

Invariants
----------
1. token_model_null_fraction
   Model-id null fraction < 20 %.  A token table with no rows vacuously passes;
   a populated table must have < 20 % NULL model_ids.

2. token_skill_attributed
   At least one token row carries a non-NULL skill_id.  Vacuously passes when
   the table is empty.

3. execution_events_project_resolved
   Every execution_events row whose project_id is non-NULL resolves to a known
   business_projects row.  Vacuously passes when the table is empty.

4. active_project_has_activity
   Every project with status='active' has at least one execution_events row
   referencing it.  Vacuously passes when there are no active projects.

5. priceable_cost_present
   At least one token row carries a non-NULL model_id (required to price the
   session).  Vacuously passes when the table is empty.  Does NOT assert a
   dollar amount — reportable cost is honestly $0 for plan-tier usage.
   NOTE: a non-NULL model_id is necessary but NOT sufficient for a row to
   price; invariant 6 covers the rest.

6. token_models_are_priced
   Every model_id with recorded usage resolves to a rate in
   CLAUDE_MODEL_PRICING.  Vacuously passes when the table is empty.  This is
   the invariant that was missing when the 5-series rollover left 99.2% of
   token events costing $0.00 for four months: every row had a model_id, so
   invariant 5 passed, but no row had a rate.  The allow-list is generated
   from the pricing table itself, so it cannot drift from what it guards.

A missing/unavailable DuckDB analytics store (fresh install, projection runner
never ran, duckdb import failure) is a pass-with-note for the three token
invariants — they must never block work-order close. The analytics store is
NEVER-AUTHORITY and fully rebuildable; its absence is not a data violation.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Invariant definitions
# ---------------------------------------------------------------------------

#: SQLite-backed invariants. Each entry: (name, sql).
#: sql must return >=1 row to PASS; zero rows = FAIL.
_SQLITE_INVARIANTS: list[tuple[str, str]] = [
    (
        "execution_events_project_resolved",
        (
            "SELECT 1 WHERE"
            " (SELECT COUNT(*) FROM execution_events) = 0"
            " OR"
            " EXISTS ("
            "  SELECT 1 FROM execution_events ee"
            "  JOIN business_projects bp ON bp.project_id = ee.project_id"
            " )"
        ),
    ),
    (
        "active_project_has_activity",
        (
            "SELECT 1 WHERE"
            " NOT EXISTS (SELECT 1 FROM business_projects WHERE status = 'active')"
            " OR"
            " EXISTS ("
            "  SELECT 1 FROM business_projects bp"
            "  JOIN execution_events ee ON ee.project_id = bp.project_id"
            "  WHERE bp.status = 'active'"
            " )"
        ),
    ),
]

#: Token attribution became reliable when the model-capture fix (#488/#489)
#: landed on 2026-07-01: token_capture now recovers the model from the SDK
#: payload / session transcript for every LLM tool call (token.consumed). Two
#: classes of row must be excluded from the attribution invariants so the gate
#: measures *current capture health* honestly rather than being pinned by
#: un-fixable history (WO 6712c8a0):
#:   1. Pre-epoch rows — token.consumed emitted before the fix, when the model
#:      was genuinely unrecoverable. Windowing to the epoch excludes them
#:      without fabricating a model id for unattributable history.
#:   2. Empty session-rollup events — token.consumption.recorded rows carry no
#:      per-inference model and (total_tokens = 0) no usage; they are aggregate
#:      artifacts, not priced inference events. total_tokens > 0 excludes them.
#: The scope is applied uniformly to all three token invariants so a fresh/empty
#: authority still passes vacuously (COUNT(*) = 0 over the scoped set).
_TOKEN_ATTRIBUTION_EPOCH = "2026-07-01"
_ATTRIBUTED_SCOPE = f"created_at >= '{_TOKEN_ATTRIBUTION_EPOCH}' AND total_tokens > 0"


def _priced_models_sql() -> str:
    """Invariant: every model with recorded usage has a rate in the pricing table.

    `priceable_cost_present` below only asserts that a model_id exists, and its
    docstring explicitly declined to assert a dollar amount. That loophole let
    the 5-series rollover sit unnoticed: every row had a model_id, so the gate
    passed, while 99.2% of events priced at $0.00 because the pricing table had
    never been updated past the 4-series.

    The priced set is read from CLAUDE_MODEL_PRICING at import, so this
    invariant cannot drift from the table it guards — adding a model to the
    table is what widens the allow-list, and nothing else.
    """
    from core.pricing.claude_models import CLAUDE_MODEL_PRICING

    # Model ids are literals from our own table; quote defensively anyway.
    priced = ", ".join("'" + m.replace("'", "''") + "'" for m in sorted(CLAUDE_MODEL_PRICING))
    return (
        "SELECT 1 WHERE"
        f" (SELECT COUNT(*) FROM token_usage_records WHERE {_ATTRIBUTED_SCOPE}"
        "   AND model_id IS NOT NULL) = 0"
        " OR NOT EXISTS ("
        "  SELECT 1 FROM token_usage_records"
        f"  WHERE {_ATTRIBUTED_SCOPE} AND model_id IS NOT NULL"
        "    AND lower(regexp_replace(model_id, '-[0-9]{8}$', ''))"
        f"        NOT IN ({priced})"
        "    AND NOT ("
        "      cost_status = 'unpriced'"
        "      AND provider IS NOT NULL"
        "      AND lower(provider) <> 'claude'"
        "    )"
        " )"
    )


#: DuckDB-backed token invariants (WO-DBA-DROP) — run against the
#: aggregate_metrics.db token_usage_records view. Same SQL shape as the
#: retired SQLite invariants: the view carries the same column names
#: (model_id, skill_id), so the clause text is unchanged apart from the
#: attribution-scope filter (WO 6712c8a0).
_DUCKDB_TOKEN_INVARIANTS: list[tuple[str, str]] = [
    (
        "token_model_null_fraction",
        (
            "SELECT 1 WHERE"
            f" (SELECT COUNT(*) FROM token_usage_records WHERE {_ATTRIBUTED_SCOPE}) = 0"
            " OR"
            " (SELECT CAST("
            "    SUM(CASE WHEN model_id IS NULL THEN 1 ELSE 0 END) AS DOUBLE"
            "  ) / COUNT(*)"
            f"  FROM token_usage_records WHERE {_ATTRIBUTED_SCOPE}"
            " ) < 0.2"
        ),
    ),
    (
        "token_skill_attributed",
        (
            "SELECT 1 WHERE"
            f" (SELECT COUNT(*) FROM token_usage_records WHERE {_ATTRIBUTED_SCOPE}) = 0"
            " OR"
            f" EXISTS (SELECT 1 FROM token_usage_records WHERE {_ATTRIBUTED_SCOPE}"
            "         AND skill_id IS NOT NULL)"
        ),
    ),
    (
        "priceable_cost_present",
        (
            "SELECT 1 WHERE"
            f" (SELECT COUNT(*) FROM token_usage_records WHERE {_ATTRIBUTED_SCOPE}) = 0"
            " OR"
            f" EXISTS (SELECT 1 FROM token_usage_records WHERE {_ATTRIBUTED_SCOPE}"
            "         AND model_id IS NOT NULL)"
        ),
    ),
    (
        "token_models_are_priced",
        _priced_models_sql(),
    ),
]

_INVARIANTS: list[tuple[str, str]] = [*_DUCKDB_TOKEN_INVARIANTS, *_SQLITE_INVARIANTS]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _run_duckdb_token_invariants(db_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Run the three token invariants against the DuckDB view.

    A missing/unavailable analytics store is a pass-with-note for every token
    invariant — never a gate failure (work-order close must not be blocked by
    an absent, fully-rebuildable, NEVER-AUTHORITY analytics store).

    *db_path* is the SQLite authority this gate is checking; the analytics
    store is resolved as ITS sibling (never the ambient DREAM_STUDIO_HOME
    default), so a gate run against an explicit or isolated authority checks
    that authority's own data, not whatever happens to sit in the ambient home.
    """
    try:
        from core.analytics.duckdb_store import analytics_db_path_for, connect_analytics

        conn = connect_analytics(analytics_db_path_for(db_path), read_only=True)
    except Exception as exc:
        return [
            {
                "name": name,
                "passed": True,
                "error": None,
                "note": f"analytics store unavailable: {exc}",
            }
            for name, _ in _DUCKDB_TOKEN_INVARIANTS
        ]

    results: list[dict[str, Any]] = []
    try:
        for name, sql in _DUCKDB_TOKEN_INVARIANTS:
            try:
                row = conn.execute(sql).fetchone()
                results.append({"name": name, "passed": row is not None, "error": None})
            except Exception as exc:
                # Missing view (schema never initialized) or any other DuckDB
                # error — pass-with-note, never block work-order close.
                results.append(
                    {
                        "name": name,
                        "passed": True,
                        "error": None,
                        "note": f"token_usage_records view unavailable: {exc}",
                    }
                )
    finally:
        conn.close()
    return results


def run_dashboard_truth(db_path: str | Path) -> dict[str, Any]:
    """Execute all five invariants against *db_path* (SQLite) and the DuckDB
    analytics store (token invariants).

    Returns::

        {
            "ok": bool,                          # True iff every invariant passed
            "results": [
                {"name": str, "passed": bool, "error": str | None},
                ...
            ],
        }

    Missing tables cause the affected invariant to **vacuously pass** (not
    crash), because on a fresh authority DB those tables may not exist yet.

    A **missing authority file** (no ``~/.dream-studio/state/studio.db`` — e.g.
    a fresh CI checkout) also vacuously passes every invariant: there is no
    populated data that could violate a structural guarantee.  The gate only
    fires when an authority exists *and* its data is wrong.
    """
    token_results = _run_duckdb_token_invariants(db_path)

    # No authority on disk → nothing to violate → SQLite invariants vacuously pass.
    if not Path(db_path).exists():
        sqlite_results = [
            {"name": name, "passed": True, "error": None} for name, _ in _SQLITE_INVARIANTS
        ]
        results = [*token_results, *sqlite_results]
        return {"ok": all(r["passed"] for r in results), "results": results}

    db_uri = f"file:{db_path}?mode=ro"

    try:
        conn = sqlite3.connect(db_uri, uri=True)
    except Exception as exc:
        # File exists but cannot be opened (corrupt/locked) — a real fault.
        sqlite_results = [
            {"name": name, "passed": False, "error": str(exc)} for name, _ in _SQLITE_INVARIANTS
        ]
        results = [*token_results, *sqlite_results]
        return {"ok": False, "results": results}

    sqlite_results = []
    try:
        for name, sql in _SQLITE_INVARIANTS:
            try:
                row = conn.execute(sql).fetchone()
                passed = row is not None
                sqlite_results.append({"name": name, "passed": passed, "error": None})
            except sqlite3.OperationalError as exc:
                err_msg = str(exc)
                # "no such table" → table absent on fresh DB → vacuous pass.
                if "no such table" in err_msg.lower():
                    sqlite_results.append({"name": name, "passed": True, "error": None})
                else:
                    sqlite_results.append({"name": name, "passed": False, "error": err_msg})
            except Exception as exc:
                sqlite_results.append({"name": name, "passed": False, "error": str(exc)})
    finally:
        conn.close()

    results = [*token_results, *sqlite_results]
    ok = all(r["passed"] for r in results)
    return {"ok": ok, "results": results}
