"""Real token attribution queries against canonical_events.

Added in TA5 (token attribution truth-up). All queries read directly from
canonical_events; zero synthetic data.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, UTC

from core.config.database import get_connection
from core.pricing.claude_models import TurnCounts, quote_cost

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def _payload_dict(raw: str | dict) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}


def _aggregate_token_rows(rows: list) -> dict:
    """Sum token counts and cost across a set of token.consumed rows."""
    input_total = 0
    output_total = 0
    cache_creation_total = 0
    cache_read_total = 0
    total_cost = 0.0
    priced_events = 0
    unpriced_events = 0

    for row in rows:
        payload = _payload_dict(row["payload"])
        inp = int(payload.get("input_tokens") or 0)
        out = int(payload.get("output_tokens") or 0)
        cc = int(payload.get("cache_creation_input_tokens") or 0)
        cr = int(payload.get("cache_read_input_tokens") or 0)
        model = payload.get("model") or ""

        input_total += inp
        output_total += out
        cache_creation_total += cc
        cache_read_total += cr
        quote = quote_cost(model, TurnCounts(inp, out, cc, cr))
        if quote.cost_usd is None:
            if inp or out or cc or cr:
                unpriced_events += 1
        else:
            priced_events += 1
            total_cost += quote.cost_usd

    total = input_total + output_total
    reported = total + cache_creation_total + cache_read_total
    if reported == 0:
        cost: float | None = 0.0
        cost_status = "empty"
    elif priced_events and unpriced_events:
        cost = round(total_cost, 6)
        cost_status = "partial"
    elif unpriced_events:
        cost = None
        cost_status = "unpriced"
    else:
        cost = round(total_cost, 6)
        cost_status = "priced"
    return {
        "total_tokens": total,
        "input_tokens": input_total,
        "output_tokens": output_total,
        "cache_creation_tokens": cache_creation_total,
        "cache_read_tokens": cache_read_total,
        "total_cost_usd": cost,
        "unpriced_events": unpriced_events,
        "cost_status": cost_status,
        "data_status": "empty" if total == 0 else "ok",
    }


def _resolve_project_names(
    project_ids: list[str], conn: sqlite3.Connection
) -> dict[str, str | None]:
    """Batch-lookup project names from business_projects using an existing connection."""
    if not project_ids:
        return {}
    placeholders = ",".join("?" for _ in project_ids)
    try:
        rows = conn.execute(
            f"SELECT project_id, name FROM business_projects WHERE project_id IN ({placeholders})",
            project_ids,
        ).fetchall()
        return {row["project_id"]: row["name"] for row in rows}
    except Exception:
        return {}


def _fetch_token_events(trace_key: str, trace_value: str, since: datetime | None) -> list:
    """Query canonical_events for token.consumed filtered by one trace field."""
    conn = get_connection()
    conn.row_factory = sqlite3.Row
    try:
        params: list = [trace_value]
        since_clause = ""
        if since is not None:
            since_clause = " AND timestamp >= ?"
            params.append(_iso(since))
        return conn.execute(
            f"""
            SELECT payload FROM canonical_events
            WHERE event_type = 'token.consumed'
              AND json_extract(trace, '$.{trace_key}') = ?
              {since_clause}
            """,
            params,
        ).fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Public query functions
# ---------------------------------------------------------------------------


def token_spend_by_project(project_id: str, since: datetime | None = None) -> dict:
    """Aggregate token.consumed events for a project.

    Returns: total tokens, total cost, attribution breakdown by status.
    """
    rows = _fetch_token_events("project_id", project_id, since)
    result = _aggregate_token_rows(rows)
    result["project_id"] = project_id
    return result


def token_spend_by_milestone(milestone_id: str, since: datetime | None = None) -> dict:
    """Aggregate token.consumed events scoped to a milestone.

    Only events whose trace.milestone_id matches are included;
    sibling milestones are excluded.
    """
    rows = _fetch_token_events("milestone_id", milestone_id, since)
    result = _aggregate_token_rows(rows)
    result["milestone_id"] = milestone_id
    return result


def token_spend_by_work_order(work_order_id: str, since: datetime | None = None) -> dict:
    """Aggregate token.consumed events scoped to a work order."""
    rows = _fetch_token_events("work_order_id", work_order_id, since)
    result = _aggregate_token_rows(rows)
    result["work_order_id"] = work_order_id
    return result


def token_spend_by_task(task_id: str, since: datetime | None = None) -> dict:
    """Aggregate token.consumed events scoped to a task."""
    rows = _fetch_token_events("task_id", task_id, since)
    result = _aggregate_token_rows(rows)
    result["task_id"] = task_id
    return result


def attribution_coverage(project_id: str | None = None) -> dict:
    """Return fully_attributed / partial / orphan breakdown for token.consumed events.

    If project_id is provided, scoped to that project. Otherwise global.
    """
    conn = get_connection()
    conn.row_factory = sqlite3.Row
    try:
        params: list = []
        project_clause = ""
        if project_id is not None:
            project_clause = " AND json_extract(trace, '$.project_id') = ?"
            params.append(project_id)

        rows = conn.execute(
            f"""
            SELECT
                json_extract(trace, '$.attribution_status') AS attribution_status,
                COUNT(*) AS cnt
            FROM canonical_events
            WHERE event_type = 'token.consumed'
              {project_clause}
            GROUP BY json_extract(trace, '$.attribution_status')
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    counts: dict[str, int] = {}
    total = 0
    for row in rows:
        status = row["attribution_status"] or "orphan"
        count = int(row["cnt"])
        counts[status] = count
        total += count

    if total == 0:
        return {
            "total_events": 0,
            "fully_attributed_pct": 0.0,
            "partial_pct": 0.0,
            "orphan_pct": 0.0,
            "data_status": "empty",
        }

    fully = counts.get("fully_attributed", 0)
    partial = counts.get("partial", 0)
    # backfill rows count as orphan for coverage purposes
    orphan = counts.get("orphan", 0) + counts.get("backfill", 0)
    # any unrecognised statuses also go to the orphan bucket
    for k, v in counts.items():
        if k not in ("fully_attributed", "partial", "orphan", "backfill"):
            orphan += v

    return {
        "total_events": total,
        "fully_attributed_count": fully,
        "partial_count": partial,
        "orphan_count": orphan,
        "fully_attributed_pct": round(fully / total * 100, 1),
        "partial_pct": round(partial / total * 100, 1),
        "orphan_pct": round(orphan / total * 100, 1),
        "data_status": "ok",
    }


def orphan_events(project_id: str | None = None, limit: int = 50) -> list[dict]:
    """Return recent orphan token.consumed events for drill-down.

    Events are considered orphans when attribution_status is NULL or 'orphan'.
    Returns a list of dicts with event_id, timestamp, trace context, and
    probable_cause hint — no raw payload or PII.
    """
    conn = get_connection()
    conn.row_factory = sqlite3.Row
    try:
        params: list = []
        project_clause = ""
        if project_id is not None:
            project_clause = " AND json_extract(trace, '$.project_id') = ?"
            params.append(project_id)
        params.append(limit)
        rows = conn.execute(
            f"""
            SELECT event_id, timestamp,
                   json_extract(trace, '$.attribution_status') AS attribution_status,
                   json_extract(trace, '$.project_id')         AS project_id,
                   json_extract(trace, '$.task_id')            AS task_id,
                   json_extract(trace, '$.work_order_id')      AS work_order_id,
                   json_extract(trace, '$.tool_name')          AS tool_name,
                   json_extract(trace, '$.session_id')         AS session_id
            FROM canonical_events
            WHERE event_type = 'token.consumed'
              AND (json_extract(trace, '$.attribution_status') = 'orphan'
                   OR json_extract(trace, '$.attribution_status') IS NULL)
              {project_clause}
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    results = []
    for row in rows:
        status = row["attribution_status"] or "orphan"
        if row["task_id"]:
            cause = "task_id present but status not updated to partial"
        elif row["project_id"]:
            cause = "project_id captured; task and work_order missing"
        elif row["session_id"]:
            cause = "session only — emitted outside active work context"
        else:
            cause = "no attribution context captured"

        results.append(
            {
                "event_id": row["event_id"],
                "timestamp": row["timestamp"],
                "attribution_status": status,
                "project_id": row["project_id"],
                "work_order_id": row["work_order_id"],
                "task_id": row["task_id"],
                "tool_name": row["tool_name"],
                "probable_cause": cause,
            }
        )
    return results


def canonical_token_metrics(days: int) -> dict:
    """Full token metrics aggregated from canonical_events.

    Drop-in replacement for TokenCollector.collect() that reads exclusively
    from canonical_events (token.consumed events). Returns empty state when
    no events exist — never fabricated.
    """
    from datetime import timedelta

    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    conn = get_connection()
    conn.row_factory = sqlite3.Row
    try:
        all_rows = conn.execute(
            """
            SELECT payload, trace, timestamp
            FROM canonical_events
            WHERE event_type = 'token.consumed'
              AND timestamp >= ?
            """,
            (cutoff,),
        ).fetchall()

        input_total = 0
        output_total = 0
        cache_read_total = 0
        total_cost = 0.0
        priced_events = 0
        unpriced_events = 0
        by_project: dict[str, dict] = {}
        by_model: dict[str, dict] = {}
        by_date: dict[str, dict] = {}

        for row in all_rows:
            payload = _payload_dict(row["payload"])
            trace = _payload_dict(row["trace"])

            inp = int(payload.get("input_tokens") or 0)
            out = int(payload.get("output_tokens") or 0)
            cc = int(payload.get("cache_creation_input_tokens") or 0)
            cr = int(payload.get("cache_read_input_tokens") or 0)
            model = payload.get("model") or ""
            project_id = trace.get("project_id") or ""

            quote = quote_cost(str(model or ""), TurnCounts(inp, out, cc, cr))
            cost = quote.cost_usd
            if cost is None and (inp or out or cc or cr):
                unpriced_events += 1
            elif cost is not None:
                priced_events += 1
                total_cost += cost
            input_total += inp
            output_total += out
            cache_read_total += cr

            if project_id:
                bucket = by_project.setdefault(
                    project_id,
                    {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost_usd": 0.0},
                )
                bucket["input_tokens"] += inp
                bucket["output_tokens"] += out
                bucket["total_tokens"] += inp + out
                if cost is not None:
                    bucket["cost_usd"] = round(bucket["cost_usd"] + cost, 6)

            if model:
                bucket = by_model.setdefault(
                    model,
                    {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost_usd": 0.0},
                )
                bucket["input_tokens"] += inp
                bucket["output_tokens"] += out
                bucket["total_tokens"] += inp + out
                if cost is not None:
                    bucket["cost_usd"] = round(bucket["cost_usd"] + cost, 6)

            ts = row["timestamp"] or ""
            date_str = ts[:10] if ts else ""
            if date_str:
                bucket = by_date.setdefault(
                    date_str,
                    {
                        "date": date_str,
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "tokens": 0,
                        "cost_usd": 0.0,
                    },
                )
                bucket["input_tokens"] += inp
                bucket["output_tokens"] += out
                bucket["tokens"] += inp + out
                if cost is not None:
                    bucket["cost_usd"] = round(bucket["cost_usd"] + cost, 6)

        project_names = _resolve_project_names(list(by_project.keys()), conn)
        for pid, bucket in by_project.items():
            name = project_names.get(pid)
            bucket["project_name"] = name if name is not None else f"Unmapped ({pid})"

    finally:
        conn.close()

    total = input_total + output_total
    timeline = sorted(by_date.values(), key=lambda x: x["date"])
    daily_average = round(total / days, 1) if days else 0.0
    if total == 0:
        reported_cost = None
        cost_status = "unknown"
        cost_visibility = "unavailable"
    elif priced_events and unpriced_events:
        reported_cost = round(total_cost, 6)
        cost_status = "partial"
        cost_visibility = "partial"
    elif unpriced_events:
        reported_cost = None
        cost_status = "unpriced"
        cost_visibility = "unavailable"
    else:
        reported_cost = round(total_cost, 6)
        cost_status = "reportable"
        cost_visibility = "reportable"

    return {
        "total_tokens": total,
        "input_tokens": input_total,
        "output_tokens": output_total,
        "total_input_tokens": input_total,
        "total_output_tokens": output_total,
        "cache_hits": cache_read_total,
        "total_cost_usd": reported_cost,
        "cost_status": cost_status,
        "cost_visibility": cost_visibility,
        "by_model": by_model,
        "by_project": by_project,
        "by_skill": {},
        "daily_average": daily_average,
        "timeline": timeline,
        "data_status": "empty" if total == 0 else "ok",
    }


def exec_time_ranges_from_canonical(days: int) -> dict[str, dict[str, float]]:
    """Min/max execution time per skill, read from canonical_events.skill.executed.

    Reads from canonical_events instead of legacy skill_invocations (TA5).
    Returns a dict keyed by skill_name with min_m / max_m in minutes.
    Returns {} when no skill.executed events exist in the requested window.
    """
    from datetime import timedelta

    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    conn = get_connection()
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT
                json_extract(payload, '$.skill_name') AS skill_name,
                MIN(CAST(json_extract(payload, '$.duration_ms') AS REAL)) AS min_ms,
                MAX(CAST(json_extract(payload, '$.duration_ms') AS REAL)) AS max_ms
            FROM canonical_events
            WHERE event_type = 'skill.executed'
              AND timestamp >= ?
              AND json_extract(payload, '$.duration_ms') IS NOT NULL
            GROUP BY json_extract(payload, '$.skill_name')
            """,
            (cutoff,),
        ).fetchall()
    finally:
        conn.close()

    return {
        row["skill_name"]: {
            "min_m": round((row["min_ms"] or 0.0) / 60_000, 4),
            "max_m": round((row["max_ms"] or 0.0) / 60_000, 4),
        }
        for row in rows
        if row["skill_name"]
    }
