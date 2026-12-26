"""Work-order brief reader for work-order start.

WO-GF-WO-LIFECYCLE: split from ``core/work_orders/start.py``. Holds
``read_work_order_brief`` — everything needed to decide whether a work order
can start (type/gate metadata, milestone/project context, pending tasks,
locked design brief, gotchas, blocking-milestone count). No logic changes —
extracted verbatim from the original module.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from core.event_store.studio_db import _connect

from .models import TERMINAL_WO_STATUSES, terminal_wo_status_placeholders
from .type_registry import WorkOrderType, get_work_order_type, is_ui_bearing


def derived_type_row(declared: WorkOrderType) -> tuple[Any, ...]:
    """The ``business_work_order_types`` columns for a type that has no row, from its declaration.

    Same column order as the SELECT in ``read_work_order_brief``: type_id, label, pre_build_gate,
    build_executor, post_build_gate, workflow_template, precondition_skill. A declared type names
    no gates, no executor and no workflow, so those are None: the work order is held to the
    universal close gates (tasks done, executable acceptance criteria, independent review unless
    exempt) and to the registry's own flags, and a pack gate waits on ``gate:register``.
    """
    return (declared.name, declared.label, None, None, None, None, None)


def _unrecognized_type_message(wo_type: str) -> str:
    return (
        f"Unrecognized work order type: {wo_type}. It is not a built-in type and no loaded pack"
        " manifest (packs.yaml contributes.work_order_types) declares it. If a pack declared it"
        " and was removed or is not installed here, restore that pack's manifest entry to start"
        " this work order; it can still be read and closed meanwhile."
    )


def read_work_order_brief(
    *,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    """Read everything needed to decide whether a work order can start.

    Returns a dict shaped like:

        {
            "ok": True | False,
            "error": str (when ok=False),
            # When ok=True:
            "work_order_id": str,
            "title": str,
            "status": str,
            "type_id": str,
            "label": str,
            "pre_gate": str | None,
            "build_exec": str | None,
            "post_gate": str | None,
            "workflow_template": str | None,
            "precondition_skill": str | None,
            "milestone_id": str | None,
            "milestone_title": str | None,
            "milestone_description": str | None,   # the prompt above this one
            "project_id": str,
            "project_name": str,
            "project_description": str | None,     # the prompt above that
            "module_boundary": list[str],          # declared source paths, if any
            "marker_project_id": str | None,
            "pending_tasks": list[{"title": str, "acceptance_criteria": str | None}],
            "brief_locked": dict | None,   # locked brief fields if UI type
            "brief_warning": bool,          # True if UI type and no locked brief
            "gotchas": list[{"severity", "title", "fix"}],
            "blocking_dependency_count": int,  # DECLARED dependencies not yet closed — blocks
            "blocking_milestone_count": int,  # earlier-milestone open WOs — ADVISORY only
        }
    """

    # Lazy import (not module-level): keeps `_require_db` a bare-name call
    # resolved against start_shared's live globals on every invocation, so
    # `patch("core.work_orders.start_shared._require_db", ...)` in tests
    # intercepts it. A static top-level import would risk binding a frozen
    # snapshot the first time this module is ever imported — if that happens
    # while some unrelated test's patch of `start_shared._require_db` is
    # active (e.g. while `unittest.mock.patch` resolves a sibling string
    # target and triggers this module's first import as a side effect), the
    # stale reference would silently outlive that test.
    from .start_shared import _require_db

    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        wo_row = conn.execute(
            "SELECT work_order_id, title, status, work_order_type, milestone_id,"
            " project_id, description"
            " FROM business_work_orders WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if wo_row is None:
            return {"ok": False, "error": f"Work order not found: {work_order_id}"}

        # `description` is the WORK ORDER'S PROMPT. It was selected by nothing and
        # delivered to nobody: the brief carried four titles from four tables and not
        # one description, so an executor was handed the name of the work and never the
        # statement of it.
        wo_id, title, wo_status, wo_type, milestone_id, project_id, description = wo_row

        import re

        def _boundary_globs(desc: str) -> list[str]:
            match = re.search(r"Module boundary:\s*([^.\n]+(?:\.[a-z]+[^.\n]*)*)", desc or "")
            if not match:
                return []
            parts = [p.strip().rstrip(".").strip() for p in match.group(1).split(",")]
            return [
                p
                for p in parts
                if p and ("/" in p or "." in p or bool(re.match(r"^[a-zA-Z0-9_-]+$", p)))
            ]

        module_boundary = _boundary_globs(description or "")

        if not wo_type:
            return {"ok": False, "error": "Work order has no type assigned"}

        type_row = conn.execute(
            "SELECT type_id, label, pre_build_gate, build_executor, post_build_gate,"
            " workflow_template, precondition_skill"
            " FROM business_work_order_types WHERE type_id = ?",
            (wo_type,),
        ).fetchone()
        if type_row is None:
            # A type the registry declares (a pack's, via its manifest) has no seeded row: the
            # row holds gates, an executor and a workflow template, which a manifest does
            # not carry yet. Derive the profile from the declaration instead of writing a row
            # (no migration, no write at import, nothing to drift from the manifest).
            declared = get_work_order_type(wo_type)
            if declared is None:
                return {"ok": False, "error": _unrecognized_type_message(wo_type)}
            type_row = derived_type_row(declared)

        (
            type_id,
            label,
            pre_gate,
            build_exec,
            post_gate,
            workflow_template,
            precondition_skill,
        ) = type_row

        milestone_title = None
        milestone_description = None
        if milestone_id:
            ms_row = conn.execute(
                "SELECT title, description FROM business_milestones" " WHERE milestone_id = ?",
                (milestone_id,),
            ).fetchone()
            milestone_title = ms_row[0] if ms_row else None
            milestone_description = ms_row[1] if ms_row else None

        proj_row = conn.execute(
            "SELECT name, description FROM business_projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        project_name = proj_row[0] if proj_row else project_id
        project_description = proj_row[1] if proj_row else None

        open_tasks = conn.execute(
            "SELECT title, acceptance_criteria FROM business_tasks"
            " WHERE work_order_id = ? AND status = 'pending' ORDER BY created_at ASC",
            (work_order_id,),
        ).fetchall()
        pending_tasks = [{"title": row[0], "acceptance_criteria": row[1]} for row in open_tasks]

        brief_locked: dict[str, Any] | None = None
        brief_warning = False
        if is_ui_bearing(type_id) and project_id:
            try:
                b_row = conn.execute(
                    "SELECT brief_id, purpose, audience, tone, design_system,"
                    " font_pairing, brand_tokens, status"
                    " FROM business_design_briefs"
                    " WHERE project_id = ? ORDER BY created_at DESC LIMIT 1",
                    (project_id,),
                ).fetchone()
                if b_row and b_row[7] == "locked":
                    brief_locked = {
                        "brief_id": b_row[0],
                        "purpose": b_row[1],
                        "audience": b_row[2],
                        "tone": b_row[3],
                        "design_system": b_row[4],
                        "font_pairing": b_row[5],
                        "brand_tokens": b_row[6],
                    }
                else:
                    brief_warning = True
            except sqlite3.OperationalError:
                brief_warning = True

        marker_project_id: str | None = None
        try:
            from emitters.claude_code.project import read_project_id

            marker_project_id = read_project_id(source_root)
        except Exception:
            pass

        gotchas: list[dict[str, Any]] = []
        try:
            gotcha_rows = conn.execute(
                "SELECT severity, title, fix FROM reg_gotchas"
                " WHERE skill_id = ? OR skill_id LIKE ?"
                " ORDER BY times_hit DESC, discovered DESC LIMIT 3",
                (build_exec or "", f"{type_id}%" if type_id else ""),
            ).fetchall()
            gotchas = [{"severity": g[0], "title": g[1], "fix": g[2]} for g in gotcha_rows]
        except Exception:
            pass

        # WO-WO-LIFECYCLE-SURFACE: DEPENDENCIES BLOCK, MILESTONE ORDER INFORMS.
        #
        # This count used to be "every incomplete work order in any earlier milestone",
        # and start refused when it was non-zero. That is the straight line, and it
        # refused to let this very work order be started: 17 work orders in earlier
        # milestones were incomplete, so the change that removes the constraint could not
        # begin under it. Operator: walking down a straight line does not always make
        # sense.
        #
        # A declared dependency is a real statement that this work cannot proceed. An
        # earlier milestone merely having open work is not — 45 open milestones exist,
        # most independent of each other, and the dependency graph (88 edges, already
        # honoured by the ready-set query) is what actually knows the difference.
        #
        # So: blocking_dependency_count is the hard gate, and blocking_milestone_count
        # is kept as ADVISORY context — reported, never refused on. Removing it entirely
        # would lose the useful signal "you are working out of milestone order"; leaving
        # it as a gate keeps a project of independent milestones single-file.
        blocking_dependency_count = conn.execute(
            "SELECT COUNT(*) FROM work_order_dependencies dep"
            " INNER JOIN business_work_orders dep_wo ON dep.depends_on_id = dep_wo.work_order_id"
            " WHERE dep.work_order_id = ? AND dep_wo.status != 'closed'",
            (wo_id,),
        ).fetchone()[0]

        blocking_milestone_count = 0
        if milestone_id:
            ms_order_row = conn.execute(
                "SELECT order_index FROM business_milestones WHERE milestone_id = ?",
                (milestone_id,),
            ).fetchone()
            if ms_order_row is not None:
                blocking_milestone_count = conn.execute(
                    "SELECT COUNT(*) FROM business_work_orders wo"
                    " LEFT JOIN business_milestones m ON wo.milestone_id = m.milestone_id"
                    " WHERE wo.project_id = ? AND m.order_index < ?"
                    f" AND wo.status NOT IN ({terminal_wo_status_placeholders()})",
                    (project_id, ms_order_row[0], *TERMINAL_WO_STATUSES),
                ).fetchone()[0]

    return {
        "ok": True,
        "work_order_id": wo_id,
        "title": title,
        "description": description,
        "status": wo_status,
        "type_id": type_id,
        "label": label,
        "pre_gate": pre_gate,
        "build_exec": build_exec,
        "post_gate": post_gate,
        "workflow_template": workflow_template,
        "blocking_dependency_count": blocking_dependency_count,
        "precondition_skill": precondition_skill,
        "milestone_id": milestone_id,
        "milestone_title": milestone_title,
        "milestone_description": milestone_description,
        "project_id": project_id,
        "project_name": project_name,
        "project_description": project_description,
        "module_boundary": module_boundary,
        "marker_project_id": marker_project_id,
        "pending_tasks": pending_tasks,
        "brief_locked": brief_locked,
        "brief_warning": brief_warning,
        "gotchas": gotchas,
        "blocking_milestone_count": blocking_milestone_count,
    }
