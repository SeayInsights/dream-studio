"""Read-only work-order queries."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.event_store.studio_db import _connect
from core.config.sqlite_readonly import connect_read_only


def _require_db(source_root: Path, dream_studio_home: Path | None) -> Path:
    # Lazy import via ds.py — see core.projects.queries._require_db for rationale.
    from interfaces.cli.ds import resolve_installed_runtime_paths

    paths = resolve_installed_runtime_paths(
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    if not paths.sqlite_path.exists():
        from core.config.sqlite_bootstrap import missing_authority_message

        raise RuntimeError(
            missing_authority_message(
                paths.sqlite_path,
                "Dream Studio SQLite authority is missing. Run `ds migrate init` first.",
            )
        )
    return paths.sqlite_path


def work_order_project(work_order_id: str, *, db_path: Path | None = None) -> str | None:
    """The work order's project id, or None when no such work order exists.

    The one lookup for this. Callers decide what a miss means -- a marker-file fallback, a
    "pass --project" message, a refusal -- but not how the row is read.
    """
    import sqlite3

    from core.work_orders.artifacts import _resolve_db

    try:
        conn = connect_read_only(_resolve_db(db_path))
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT project_id FROM business_work_orders WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return str(row[0]) if row and row[0] else None


def list_work_orders(
    *,
    project_id: str | None = None,
    status_filter: str | None = None,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    db_path = _require_db(source_root, dream_studio_home)

    conditions: list[str] = []
    params: list[Any] = []
    if project_id:
        conditions.append("wo.project_id = ?")
        params.append(project_id)
    if status_filter:
        conditions.append("wo.status = ?")
        params.append(status_filter)
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    query = (
        "SELECT wo.work_order_id, wo.title, wo.work_order_type, wo.status,"
        " wo.priority,"
        " m.title AS milestone_title"
        " FROM business_work_orders wo"
        " LEFT JOIN business_milestones m ON wo.milestone_id = m.milestone_id"
        f" {where}"
        # PRIORITY FIRST, THEN AGE. This read `created_at ASC` alone, so a defect a review
        # lane registered today queued behind every older work order -- the opposite of
        # what a lane finding or a red `main` means. CASE rather than a plain column sort
        # because the levels are ordered by urgency, not alphabetically: `backlog` would
        # otherwise sort first and `normal` ahead of `defect`.
        " ORDER BY CASE wo.priority"
        " WHEN 'blocker' THEN 0 WHEN 'defect' THEN 1 WHEN 'normal' THEN 2"
        " WHEN 'backlog' THEN 3 ELSE 2 END,"
        " wo.created_at ASC"
    )

    with _connect(db_path) as conn:
        rows = conn.execute(query, params).fetchall()

    work_orders = [
        {
            "id": r[0],
            "title": r[1],
            "type": r[2] or "",
            "status": r[3],
            # Surfaced, not just sorted on. A caller shown a list in an order it cannot
            # see the reason for has to take the order on trust.
            "priority": r[4],
            "milestone": r[5] or "",
        }
        for r in rows
    ]
    return {"ok": True, "work_orders": work_orders}


def list_tasks(
    *,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        wo_row = conn.execute(
            "SELECT work_order_id, title FROM business_work_orders WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if wo_row is None:
            return {"ok": False, "error": f"Work order not found: {work_order_id}"}
        has_ac = verbose and any(
            r[1] == "acceptance_criteria"
            for r in conn.execute("PRAGMA table_info(business_tasks)").fetchall()
        )
        if verbose:
            extra = ", acceptance_criteria" if has_ac else ""
            select_cols = f"task_id, title, status, description{extra}"
        else:
            select_cols = "task_id, title, status"
        rows = conn.execute(
            f"SELECT {select_cols} FROM business_tasks"
            " WHERE work_order_id = ? ORDER BY created_at ASC",
            (work_order_id,),
        ).fetchall()

    tasks: list[dict[str, Any]] = []
    for row in rows:
        if verbose and has_ac:
            t_id, t_title, t_status, t_desc, t_ac = row
        elif verbose:
            t_id, t_title, t_status, t_desc = row
            t_ac = None
        else:
            t_id, t_title, t_status = row
            t_desc = None
            t_ac = None
        if t_status == "complete":
            indicator = "[x]"
        elif t_status == "in_progress":
            indicator = "[~]"
        else:
            indicator = "[ ]"
        entry: dict[str, Any] = {
            "task_id": t_id,
            "title": t_title,
            "status": t_status,
            "indicator": indicator,
        }
        if verbose:
            entry["description"] = t_desc
            if t_ac:
                entry["acceptance_criteria"] = t_ac
        tasks.append(entry)

    return {"ok": True, "work_order_id": work_order_id, "tasks": tasks}


def _dependency_edges(
    conn: Any,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """Every dependency edge, indexed from both ends: (depends_on, blocks) by work order id.

    The one read of `work_order_dependencies`; `get_work_order` takes one work order's two
    lists from it and `dependency_graph` takes every work order's, so the two views cannot
    disagree about an edge. An end that is not a work order any more reports status
    ``missing`` rather than a blank, because a dangling edge is itself something to see.
    """
    titles = {
        r[0]: (r[1], r[2])
        for r in conn.execute("SELECT work_order_id, title, status FROM business_work_orders")
    }

    def end(other_id: str) -> dict[str, Any]:
        title, status = titles.get(other_id, (None, "missing"))
        return {"work_order_id": other_id, "title": title, "status": status}

    depends_on: dict[str, list[dict[str, Any]]] = {}
    blocks: dict[str, list[dict[str, Any]]] = {}
    for waiting, needed in conn.execute(
        "SELECT work_order_id, depends_on_id FROM work_order_dependencies ORDER BY created_at ASC"
    ).fetchall():
        depends_on.setdefault(waiting, []).append(end(needed))
        blocks.setdefault(needed, []).append(end(waiting))
    return depends_on, blocks


def _boundary_amendments(conn: Any, work_order_id: str) -> list[dict[str, Any]]:
    """The boundary's amendment history, read where `amend_module_boundary` writes it.

    It emits ``work_order.boundary_amended`` and nothing else keeps the prior value, so the
    history is the work order's events in the order they happened. A payload that does not
    parse is reported as such rather than dropped: an amendment that cannot be read back is
    still an amendment that happened.
    """
    import json

    rows = conn.execute(
        "SELECT event_timestamp, payload FROM business_canonical_events"
        " WHERE work_order_id = ? AND event_type = 'work_order.boundary_amended'"
        " ORDER BY event_timestamp ASC, received_at ASC",
        (work_order_id,),
    ).fetchall()
    history: list[dict[str, Any]] = []
    for stamp, raw in rows:
        try:
            payload = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        except (TypeError, ValueError):
            history.append({"at": stamp, "error": "payload could not be parsed"})
            continue
        history.append(
            {
                "at": stamp,
                "previous": payload.get("previous"),
                "module_boundary": payload.get("module_boundary"),
                "reason": payload.get("reason"),
            }
        )
    return history


def get_work_order(
    *,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    """The whole of one work order, in any status, including one never started.

    Every other read answers a slice: `list` returns six columns, `tasks` omits what a
    task is for unless asked, `packet` reads a file that exists only once a work order has
    been started, and `project state` shows a description only for the ready set. So what
    was authored could not be read back without SQL. This is the one read that returns all
    of it, and ``description_length`` makes a short write visible -- a description that
    arrived truncated otherwise reads as a complete, shorter one.
    """
    from core.work_orders.admission import DECLARED_PREFIX
    from core.work_orders.boundary import boundary_globs

    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT wo.work_order_id, wo.title, wo.description, wo.work_order_type,"
            " wo.priority, wo.status, wo.project_id, wo.milestone_id, m.title,"
            " wo.originating_symptom, wo.sequence_order"
            " FROM business_work_orders wo"
            " LEFT JOIN business_milestones m ON wo.milestone_id = m.milestone_id"
            " WHERE wo.work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": f"Work order not found: {work_order_id}"}

        task_rows = conn.execute(
            "SELECT task_id, title, status, description, acceptance_criteria"
            " FROM business_tasks WHERE work_order_id = ? ORDER BY created_at ASC",
            (work_order_id,),
        ).fetchall()
        edges_out, edges_in = _dependency_edges(conn)
        amendments = _boundary_amendments(conn, work_order_id)

    description = row[2] or ""
    tasks: list[dict[str, Any]] = []
    for t_id, t_title, t_status, t_desc, t_ac in task_rows:
        entry: dict[str, Any] = {
            "task_id": t_id,
            "title": t_title,
            "status": t_status,
            "description": t_desc,
            "acceptance_criteria": t_ac,
        }
        # A declared reason is folded into the description by `compose_declared_reason`;
        # surfaced on its own so a task with no criterion says why, without the reader
        # having to know where to look.
        if t_desc and DECLARED_PREFIX in t_desc:
            entry["why"] = t_desc.split(DECLARED_PREFIX, 1)[1].strip()
        tasks.append(entry)

    return {
        "ok": True,
        "work_order_id": row[0],
        "title": row[1],
        "description": description,
        "description_length": len(description),
        "type": row[3] or "",
        "priority": row[4],
        "status": row[5],
        "project_id": row[6],
        "milestone": {"id": row[7], "title": row[8] or ""},
        "originating_symptom": row[9],
        "sequence_order": row[10],
        "module_boundary": boundary_globs(description),
        "boundary_amendments": amendments,
        "tasks": tasks,
        "depends_on": edges_out.get(work_order_id, []),
        "blocks": edges_in.get(work_order_id, []),
    }


def dependency_graph(
    *,
    project_id: str | None = None,
    include_closed: bool = False,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    """Which work orders wait on which: each one's blockers, what it blocks, ready or not.

    WO b57fb55f. The edges lived only in `work_order_dependencies`, which no command read.
    The edges come from `_dependency_edges`, the read `get_work_order` takes one work
    order's two lists from, so the two views cannot disagree about an edge; the ready set is
    `core.projects.queries.ready_work_orders` rather than a second statement of what
    "ready" means.

    Closed work orders are left out by default -- an edge to one is satisfied, and a
    ready-set view that lists a thousand finished rows hides the dozen that matter. An edge
    whose other end is closed is still shown on the open work order, with that status, so
    the reason it is not blocking is visible. ``ready`` means "in the ready set" exactly as
    `ds project state` reports it, so a work order already in progress is in it.
    """
    from core.projects.queries import ready_work_orders

    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        conditions: list[str] = []
        params: list[Any] = []
        if project_id:
            conditions.append("project_id = ?")
            params.append(project_id)
        if not include_closed:
            conditions.append("status != 'closed'")
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        nodes = conn.execute(
            "SELECT work_order_id, title, status, project_id, sequence_order"
            f" FROM business_work_orders {where}"
            " ORDER BY project_id, sequence_order ASC NULLS LAST, created_at ASC",
            params,
        ).fetchall()
        edges_out, edges_in = _dependency_edges(conn)
        ready: set[str] = set()
        for pid in sorted({n[3] for n in nodes if n[3]}):
            ready.update(entry["work_order_id"] for entry in ready_work_orders(conn, pid))

    work_orders = []
    for wo_id, title, status, pid, order in nodes:
        blockers = edges_out.get(wo_id, [])
        work_orders.append(
            {
                "work_order_id": wo_id,
                "title": title,
                "status": status,
                "project_id": pid,
                "sequence_order": order,
                "depends_on": blockers,
                "blocks": edges_in.get(wo_id, []),
                "blocked": any(b["status"] != "closed" for b in blockers),
                "ready": wo_id in ready,
            }
        )
    return {
        "ok": True,
        "work_orders": work_orders,
        "ready_count": sum(1 for w in work_orders if w["ready"]),
        "edge_count": sum(len(w["depends_on"]) for w in work_orders),
    }
