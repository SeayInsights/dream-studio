"""Read-only project queries.

Skills, workflows, and hooks should import these directly instead of
shelling out to `ds project list`, `ds project status`, `ds project next`,
or `ds project state`. Each function returns a dict; the CLI wrapper in
`interfaces/cli/ds.py` is responsible for serialization.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from core.event_store.studio_db import _connect
from core.work_orders.type_registry import get_work_order_type


def _require_db(source_root: Path, dream_studio_home: Path | None) -> Path:
    # Lazy import via `interfaces.cli.ds` so tests that patch
    # `interfaces.cli.ds.resolve_installed_runtime_paths` flow through to
    # callers in `core.*` without breaking the architectural direction at
    # import time. `interfaces.cli.ds` re-exports the function from
    # `core.installed_runtime`, so this is a re-route, not a new dependency.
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


def get_project_list(
    *,
    status_filter: str = "active",
    include_deleted: bool = False,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        if include_deleted:
            rows = conn.execute(
                "SELECT project_id, name, description, status, created_at FROM business_projects"
                " ORDER BY created_at DESC",
            ).fetchall()
        elif status_filter == "all":
            # WO-PROJECT-REG-HARDENING: 'all' means every non-deleted status
            # (active/paused/archived); --include-deleted adds the deleted rows.
            rows = conn.execute(
                "SELECT project_id, name, description, status, created_at FROM business_projects"
                " WHERE status != 'deleted' ORDER BY created_at DESC",
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT project_id, name, description, status, created_at FROM business_projects"
                " WHERE status = ? ORDER BY created_at DESC",
                (status_filter,),
            ).fetchall()
    projects = [
        {
            "project_id": r[0],
            "name": r[1],
            "description": r[2],
            "status": r[3],
            "created_at": r[4],
        }
        for r in rows
    ]
    return {"ok": True, "projects": projects}


def get_project_status(
    *,
    project_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        proj = conn.execute(
            "SELECT project_id, name, status FROM business_projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if proj is None:
            return {"ok": False, "error": f"Project not found: {project_id}"}
        milestone_count = conn.execute(
            "SELECT COUNT(*) FROM business_milestones WHERE project_id = ?",
            (project_id,),
        ).fetchone()[0]
        work_order_count = conn.execute(
            "SELECT COUNT(*) FROM business_work_orders WHERE project_id = ?",
            (project_id,),
        ).fetchone()[0]
        open_work_order_count = conn.execute(
            "SELECT COUNT(*) FROM business_work_orders WHERE project_id = ? AND status = 'created'",
            (project_id,),
        ).fetchone()[0]
    return {
        "ok": True,
        "project_id": proj[0],
        "name": proj[1],
        "status": proj[2],
        "milestone_count": milestone_count,
        "work_order_count": work_order_count,
        "open_work_order_count": open_work_order_count,
    }

    # WO-LOOP-TEXT-STALE follow-on: LEFT JOIN, not INNER.
    #
    # ready_work_orders() was changed to a LEFT JOIN in PR #681 so milestone-less work
    # orders stopped being dropped. THIS function was not, and it is the one the
    # autonomous loop actually calls (`ds project state` -> next_work_order). So two
    # milestone-less work orders on the live authority were invisible to the selector
    # while being visible to the ready set -- the two readers disagreed about what work
    # exists.
    #
    # Found by a test written to pin the loop's PROSE against the engine: the corrected
    # prose claimed milestone-less work orders were included, the test checked the engine,
    # and the engine said otherwise. The correction was false when written.
    #
    # NULL order_index sorts LAST (`m.order_index IS NULL` first in the ORDER BY). SQLite
    # orders NULL first in ASC, which would have let a milestone-less work order jump
    # ahead of every milestone -- the opposite of "milestone order is advisory".


def get_next_work_order(
    *,
    project_id: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    db_path = _require_db(source_root, dream_studio_home)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT wo.work_order_id, wo.title, wo.work_order_type, m.title AS milestone_title"
            " FROM business_work_orders wo"
            " LEFT JOIN business_milestones m ON wo.milestone_id = m.milestone_id"
            " WHERE wo.project_id = ? AND wo.status = 'in_progress'"
            " ORDER BY m.order_index IS NULL, m.order_index ASC, wo.sequence_order ASC NULLS LAST, wo.created_at ASC"
            " LIMIT 1",
            (project_id,),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT wo.work_order_id, wo.title, wo.work_order_type, m.title AS milestone_title"
                " FROM business_work_orders wo"
                " LEFT JOIN business_milestones m ON wo.milestone_id = m.milestone_id"
                # WO-WO-LIFECYCLE-SURFACE: the MIN(order_index) filter is GONE. It
                # restricted every answer to the single lowest-numbered milestone with
                # open work, so independent milestones were invisible no matter what the
                # dependency graph said — the straight line, imposed on top of a graph
                # that already knew better. Dependencies still gate (NOT EXISTS below);
                # order_index is now only a tie-break in the ORDER BY.
                " WHERE wo.project_id = ? AND wo.status = 'created'"
                " AND NOT EXISTS ("
                "   SELECT 1 FROM work_order_dependencies dep"
                "   INNER JOIN business_work_orders dep_wo"
                "     ON dep.depends_on_id = dep_wo.work_order_id"
                "   WHERE dep.work_order_id = wo.work_order_id"
                "     AND dep_wo.status != 'closed'"
                " )"
                " ORDER BY m.order_index IS NULL, m.order_index ASC, wo.sequence_order ASC NULLS LAST,"
                "          wo.created_at ASC LIMIT 1",
                (project_id,),
            ).fetchone()
    if row is None:
        return {"ok": True, "work_order": None, "message": "No open work orders"}
    wo_id = row[0]
    return {
        "ok": True,
        "work_order": {
            "work_order_id": wo_id,
            "title": row[1],
            "work_order_type": row[2],
            "milestone": row[3] or "",
            "next_command": f"ds work-order start {wo_id}",
        },
    }


def _match_cwd_project(conn: Any, cwd: Path) -> dict[str, Any] | None:
    """Return {project_id, name, project_path} for the registered project whose
    project_path contains ``cwd`` (longest match, active preferred), else None.

    Mirrors runtime.lib.enforcement.match_registered_project but runs against the
    passed connection so it honors the resolved (possibly test) authority DB. This
    lets project-state/resume tell whether the current repo is a registered project
    or an unregistered brownfield candidate (WO-BROWNFIELD-DETECT).
    """
    try:
        cwd_res = Path(cwd).resolve()
    except Exception:
        return None
    try:
        rows = conn.execute(
            "SELECT project_id, name, status, project_path FROM business_projects"
            " WHERE status IN ('active', 'paused') AND project_path IS NOT NULL"
        ).fetchall()
    except Exception:
        return None
    candidates: list[tuple[bool, int, int, Any]] = []
    for i, row in enumerate(rows):
        try:
            root = Path(row["project_path"]).resolve()
            cwd_res.relative_to(root)  # ValueError if cwd is not under root
        except (ValueError, OSError):
            continue
        # active preferred (False sorts first), then longest project_path; i breaks ties.
        candidates.append((row["status"] != "active", -len(str(root)), i, row))
    if not candidates:
        return None
    best = min(candidates)[3]
    return {
        "project_id": best["project_id"],
        "name": best["name"],
        "project_path": best["project_path"],
    }


def _project_root_for(conn: Any, project_id: str) -> Path | None:
    """The project's declared code root, for checkout-presence checks."""
    try:
        row = conn.execute(
            "SELECT project_path FROM business_projects WHERE project_id = ?", (project_id,)
        ).fetchone()
    except Exception:  # noqa: BLE001 - an advisory must never break project state
        return None
    if not row or not row[0]:
        return None
    candidate = Path(row[0])
    return candidate if candidate.is_dir() else None


def ready_work_orders(
    conn: Any, project_id: str, *, project_root: Path | None = None
) -> list[dict[str, Any]]:
    """Every work order that could be worked right now, across ALL milestones.

    WO-WO-LIFECYCLE-SURFACE. Operator: walking down a straight line does not always make
    sense — fan out across separate milestones or work orders where they are independent.

    THE STRAIGHT LINE WAS IMPOSED, NOT DERIVED. Two places enforced it and neither
    consulted independence:

      - ``get_next_work_order`` filtered to ``m.order_index = (SELECT MIN(...))``, so only
        the lowest-numbered milestone with open work was ever offered;
      - ``start_work_order`` REFUSED while any earlier milestone had open work — it
        refused to let this work order start, "17 work order(s) in earlier milestones are
        incomplete", which is the plainest possible demonstration.

    The dependency graph was already correct and already honoured (88 edges); milestone
    ordering sat on top and overrode it. Dependencies are the constraint; ``order_index``
    is a tie-break hint.

    ABSENT DEPENDENCIES ARE NOT VERIFIED INDEPENDENCE. 88 edges across 481 sequenced work
    orders means most declare none, so ``declared_dependencies: 0`` means "nothing was
    declared", NOT "checked and safe to parallelise". Each entry reports it rather than
    implying it — the absent-is-not-clean rule this milestone keeps relearning.
    """
    rows = conn.execute(
        "SELECT wo.work_order_id, wo.title, wo.status, wo.work_order_type,"
        " wo.sequence_order, wo.description,"
        " m.milestone_id, m.title AS milestone_title, m.order_index,"
        " (SELECT COUNT(*) FROM business_tasks t"
        "  WHERE t.work_order_id = wo.work_order_id AND t.status = 'pending') AS pending_tasks,"
        " (SELECT COUNT(*) FROM work_order_dependencies dep"
        "  WHERE dep.work_order_id = wo.work_order_id) AS declared_dependencies"
        " FROM business_work_orders wo"
        " LEFT JOIN business_milestones m ON wo.milestone_id = m.milestone_id"
        " WHERE wo.project_id = ? AND wo.status IN ('created', 'in_progress')"
        " AND (wo.status = 'in_progress' OR NOT EXISTS ("
        "   SELECT 1 FROM work_order_dependencies dep"
        "   INNER JOIN business_work_orders dep_wo"
        "     ON dep.depends_on_id = dep_wo.work_order_id"
        "   WHERE dep.work_order_id = wo.work_order_id"
        "     AND dep_wo.status != 'closed'"
        " ))"
        " ORDER BY wo.status DESC, m.order_index ASC NULLS LAST,"
        "          wo.sequence_order ASC NULLS LAST, wo.created_at ASC",
        (project_id,),
    ).fetchall()

    ready: list[dict[str, Any]] = []
    for r in rows:
        ready.append(
            {
                "work_order_id": r[0],
                "title": r[1],
                "status": r[2],
                "type": r[3],
                "sequence_order": r[4],
                "_description": r[5],
                "milestone_id": r[6],
                "milestone": r[7],
                "milestone_order": r[8],
                "pending_tasks": r[9],
                "declared_dependencies": r[10],
                "independence": (
                    "unblocked; no declared dependencies — independence NOT verified"
                    if not r[10]
                    else f"unblocked; {r[10]} declared dependenc(y/ies), all closed"
                ),
            }
        )

    # Overlapping module boundaries between concurrently-runnable work orders. Independent
    # in the dependency graph can still mean the same files, and fan-out makes that likely
    # rather than theoretical. Advisory: a shared file is sometimes fine, and a gate that
    # refused would make fan-out unusable.
    #
    # There is NO module_boundary COLUMN — the boundary is declared in the description as
    # "Module boundary: a, b, c." and parsed by core.work_orders.boundary.boundary_globs,
    # which admission and verify already share. I assumed a column and the query
    # raised `no such column: wo.module_boundary`; reusing the one parser is both correct
    # and the reason those two consumers cannot drift apart.
    # NOT guarded. This import used to sit in `except Exception: return ready`, which turned a
    # broken install into a plausible answer: no module boundaries, no overlap warnings and no
    # checkout verdicts, with nothing saying why. A project-state surface that cannot read its
    # own parser has to fail where the operator can see it, not report a quieter, wrong set.
    from core.work_orders.boundary import boundary_globs

    for entry in ready:
        entry["module_boundary"] = boundary_globs(entry.pop("_description", "") or "")
    for entry in ready:
        mine = set(entry["module_boundary"])
        if not mine:
            continue
        clash = [
            f"{other['work_order_id'][:8]} ({', '.join(sorted(mine & set(other['module_boundary'])))})"
            for other in ready
            if other is not entry and mine & set(other["module_boundary"])
        ]
        if clash:
            entry["boundary_overlap"] = (
                f"shares declared boundary with {'; '.join(clash)}"
                " — running these together may collide on the same files"
            )

    # IS THE DELIVERABLE EVEN IN THIS CHECKOUT? Operator: add that piece.
    #
    # The set told me eac7f657 had 0 pending tasks, I read that as closable, and the close
    # correctly refused — its TEST-CHECKs reported "could not run: pytest USAGE ERROR"
    # because tests/unit/test_deterministic_first.py lives on a parked branch and is not
    # present here. "Finished" and "closable from where you are standing" are different
    # facts, and the set was only reporting the first.
    #
    # Checked by FILE EXISTENCE of the paths its TEST-CHECKs name — cheap, deterministic,
    # and exactly the thing that failed. No pytest collection: this runs on every project
    # state, and a subprocess per work order would make the surface too slow to use.
    root = Path(project_root) if project_root else None
    for entry in ready:
        files: set[str] = set()
        for (criteria,) in conn.execute(
            "SELECT acceptance_criteria FROM business_tasks WHERE work_order_id = ?",
            (entry["work_order_id"],),
        ).fetchall():
            for line in (criteria or "").splitlines():
                match = re.match(r"\s*TEST-CHECK:\s*([^\s:]+\.py)", line, re.IGNORECASE)
                if match:
                    files.add(match.group(1))
        if not files:
            entry["checkout"] = "unknown — no file-bearing TEST-CHECK declared"
            continue
        if root is None:
            entry["checkout"] = "unknown — no project root resolved for this project"
            continue
        missing = sorted(f for f in files if not (root / f).is_file())
        if not missing:
            entry["checkout"] = "present"
            continue

        # ABSENT MEANS TWO DIFFERENT THINGS, and the first wording conflated them —
        # 27 of 43 entries were told their work "lives elsewhere" when most simply had
        # not been written yet. For an unstarted work order with nothing completed, a
        # missing test file is the expected state, not a warning.
        done = conn.execute(
            "SELECT COUNT(*) FROM business_tasks"
            " WHERE work_order_id = ? AND status = 'complete'",
            (entry["work_order_id"],),
        ).fetchone()[0]
        names = ", ".join(missing[:3])
        if done:
            entry["checkout"] = (
                f"NOT in this checkout: {names} — but {done} task(s) are complete, so the"
                " work exists on another branch or worktree. It cannot close from here."
            )
        else:
            entry["checkout"] = f"not written yet: {names} — expected for work that has not started"
    return ready


def get_project_state(
    *,
    source_root: Path,
    dream_studio_home: Path | None = None,
    planning_root: Path | None = None,
) -> dict[str, Any]:
    """Single-call project state — active project + next WO + gates + brief + tasks + gotchas."""

    from core.work_orders.close import run_gate_check

    db_path = _require_db(source_root, dream_studio_home)
    p_root = planning_root or Path.cwd() / ".planning"

    # WO-BYPASS-TELEMETRY: recent enforcement escape-hatch activity, surfaced in
    # the one-command state so bypasses are visible where the operator orients.
    try:
        from core.health.doctor_bypass import bypass_audit

        _ba = bypass_audit(db_path)
        bypass_summary: dict[str, Any] = {
            "last_7d_total": _ba["total"],
            "rules": {k: v["count"] for k, v in _ba["by_rule"].items()},
            "gates": {k: v["count"] for k, v in _ba["gate_bypasses"].items()},
        }
    except Exception:
        bypass_summary = {"last_7d_total": 0, "note": "unavailable"}

    # WO-FALSIFY-FIRST-PASS (gap WO 5ed752d7): open UNVERIFIED residual risk,
    # aggregated across the project's non-closed work orders. Risk that only
    # appears when you happen to close one WO is still effectively invisible;
    # this puts it where operators and agents orient.
    def _unverified_for(project_id: str) -> dict[str, Any]:
        try:
            from core.work_orders.unverified_summary import project_unverified_summary

            return project_unverified_summary(project_id, planning_root=p_root, db_path=db_path)
        except Exception:
            return {"total": 0, "work_orders": [], "unreadable": [], "note": "unavailable"}

    # WO-MAINRED-VISIBILITY: the post-merge full-ci verdict for main, surfaced
    # where operators and agents orient. Advisory; unknown stays unknown.
    try:
        from core.health.main_ci import CACHE_MAX_AGE_SECONDS, main_ci_status, main_ci_warning

        # WO-MAINCI-CACHE: project state runs on every resume, so it accepts a
        # recent cached answer rather than paying a gh round trip each time. A
        # cached result carries its age; `close` still reads live.
        main_ci: dict[str, Any] = main_ci_status(
            repo_root=source_root, max_age_seconds=CACHE_MAX_AGE_SECONDS
        )
        _mc_warning = main_ci_warning(main_ci)
        if _mc_warning:
            main_ci["warning"] = _mc_warning
    except Exception:
        main_ci = {"status": "unknown", "red": False, "reason": "unavailable"}

    with _connect(db_path) as conn:
        projects_raw = conn.execute(
            # Paused projects are registered and live: omitting them made state claim
            # there was nothing and send the operator to re-register what exists. Active
            # first, then paused, each newest first.
            "SELECT project_id, name, status FROM business_projects"
            " WHERE status IN ('active', 'paused')"
            " ORDER BY (status = 'active') DESC, updated_at DESC"
        ).fetchall()

        # Is the current repo a registered project, or an unregistered brownfield
        # candidate? (WO-BROWNFIELD-DETECT) — lets resume answer directly instead
        # of narrating the globally-active project.
        cwd_project = _match_cwd_project(conn, source_root)
        cwd_fields = {"cwd_registered": cwd_project is not None, "cwd_project": cwd_project}

        # cwd-first ordering (WO-PROJECT-REG-HARDENING task 3): the project resolved
        # from the current repo comes first — even if it is paused — so working repo
        # B surfaces B's state rather than the globally-active project A. Then the
        # active projects in their existing order.
        to_process: list[Any] = []
        seen_ids: set[str] = set()
        if cwd_project is not None:
            cwd_row = conn.execute(
                "SELECT project_id, name, status FROM business_projects WHERE project_id = ?",
                (cwd_project["project_id"],),
            ).fetchone()
            if cwd_row is not None:
                to_process.append(cwd_row)
                seen_ids.add(cwd_row["project_id"])
        for proj in projects_raw:
            if proj["project_id"] not in seen_ids:
                to_process.append(proj)
                seen_ids.add(proj["project_id"])

        if not to_process:
            return {
                "ok": True,
                "projects": [],
                "next_action": "No active or paused projects. Run `ds project register` to add one.",
                "bypass_summary": bypass_summary,
                "main_ci": main_ci,
                **cwd_fields,
            }

        result_projects: list[dict[str, Any]] = []
        for proj in to_process:
            pid = proj["project_id"]

            wo_row = conn.execute(
                # `wo.description` and `m.description` are the PROMPTS. An operator
                # orienting with `ds project state` was shown the next work order's
                # title and its milestone's title and neither statement of intent --
                # the same gap the executor had at `work-order start`.
                "SELECT wo.work_order_id, wo.title, wo.status, wo.work_order_type,"
                " wo.description, m.description AS milestone_description,"
                " m.milestone_id, m.title AS milestone_title, m.order_index,"
                " wot.label, wot.pre_build_gate, wot.build_executor, wot.post_build_gate,"
                " wot.workflow_template, wot.precondition_skill, wot.task_generator,"
                " (SELECT COUNT(*) FROM business_tasks t"
                "  WHERE t.work_order_id = wo.work_order_id AND t.status = 'pending') AS pending_tasks,"
                " (SELECT COUNT(*) FROM business_tasks t"
                "  WHERE t.work_order_id = wo.work_order_id) AS total_tasks"
                " FROM business_work_orders wo"
                " INNER JOIN business_milestones m ON wo.milestone_id = m.milestone_id"
                " LEFT JOIN business_work_order_types wot ON wot.type_id = wo.work_order_type"
                " WHERE wo.project_id = ? AND wo.status IN ('created', 'in_progress')"
                " AND (wo.status = 'in_progress' OR NOT EXISTS ("
                "   SELECT 1 FROM work_order_dependencies dep"
                "   INNER JOIN business_work_orders dep_wo"
                "     ON dep.depends_on_id = dep_wo.work_order_id"
                "   WHERE dep.work_order_id = wo.work_order_id"
                "     AND dep_wo.status != 'closed'"
                " ))"
                " ORDER BY m.order_index ASC, wo.sequence_order ASC NULLS LAST, wo.created_at ASC"
                " LIMIT 1",
                (pid,),
            ).fetchone()

            brief_row = None
            try:
                brief_row = conn.execute(
                    "SELECT brief_id, status, purpose, audience, tone, design_system,"
                    " font_pairing, brand_tokens FROM business_design_briefs"
                    " WHERE project_id = ? ORDER BY created_at DESC LIMIT 1",
                    (pid,),
                ).fetchone()
            except Exception:
                pass

            brief_info: dict[str, Any] | None = None
            if brief_row:
                fields = [
                    "purpose",
                    "audience",
                    "tone",
                    "design_system",
                    "font_pairing",
                    "brand_tokens",
                ]
                filled = sum(1 for f in fields if brief_row[f])
                brief_info = {
                    "brief_id": brief_row["brief_id"],
                    "status": brief_row["status"],
                    "fields_filled": filled,
                    "fields_total": len(fields),
                }

            wo_info: dict[str, Any] | None = None
            next_action = "No open work orders. All milestones may be complete."

            if wo_row:
                wo_type = wo_row["work_order_type"]
                build_exec = wo_row["build_executor"]
                pre_gate = wo_row["pre_build_gate"]
                precondition_skill = wo_row["precondition_skill"]
                workflow_template = wo_row["workflow_template"]
                task_generator = wo_row["task_generator"] or "ds-core:plan"
                # A declared type with no seeded row (a pack's) has no label column.
                declared_type = get_work_order_type(wo_type)
                type_label = wo_row["label"] or (declared_type.label if declared_type else None)

                gate_satisfied = True
                if pre_gate:
                    gate_passed, _ = run_gate_check(
                        pre_gate,
                        planning_root=p_root,
                        work_order_id=wo_row["work_order_id"],
                        project_id=pid,
                        conn=conn,
                    )
                    gate_satisfied = gate_passed

                gotcha_rows: list[Any] = []
                try:
                    gotcha_rows = conn.execute(
                        "SELECT severity, title, fix FROM reg_gotchas"
                        " WHERE skill_id = ? OR skill_id LIKE ?"
                        " ORDER BY times_hit DESC, discovered DESC LIMIT 3",
                        (build_exec or "", f"{wo_type}%" if wo_type else ""),
                    ).fetchall()
                except Exception:
                    pass

                gotchas = [
                    {"severity": g["severity"], "title": g["title"], "fix": g["fix"]}
                    for g in gotcha_rows
                ]

                if not gate_satisfied and pre_gate:
                    skill_hint = precondition_skill or "ds design-brief lock"
                    next_action = (
                        f"Gate `{pre_gate}` is not satisfied. "
                        f"Invoke `{skill_hint}` to resolve it."
                    )
                elif wo_row["total_tasks"] == 0:
                    next_action = (
                        f"No tasks defined for this work order. "
                        f"Invoke `{task_generator}` to decompose tasks, "
                        f"then `ds work-order start {wo_row['work_order_id']}`."
                    )
                elif wo_row["status"] == "created":
                    next_action = f"Run: ds work-order start {wo_row['work_order_id']}"
                else:
                    next_action = (
                        f"Work order in progress. Complete remaining tasks, "
                        f"then: ds work-order close {wo_row['work_order_id']}"
                    )

                wo_info = {
                    "work_order_id": wo_row["work_order_id"],
                    "title": wo_row["title"],
                    "description": wo_row["description"],
                    "milestone_description": wo_row["milestone_description"],
                    "status": wo_row["status"],
                    "type": wo_type,
                    "type_label": type_label,
                    "workflow_template": workflow_template,
                    "pending_tasks": wo_row["pending_tasks"],
                    "total_tasks": wo_row["total_tasks"],
                    "gates": {
                        "pre_build": pre_gate,
                        "pre_build_satisfied": gate_satisfied,
                        "precondition_skill": precondition_skill,
                        "build_executor": build_exec,
                        "post_build": wo_row["post_build_gate"],
                    },
                    "design_brief": brief_info,
                    "milestone": {
                        "milestone_id": wo_row["milestone_id"],
                        "title": wo_row["milestone_title"],
                        "order_index": wo_row["order_index"],
                    },
                    "gotchas": gotchas,
                }

                # WO-SEPARATE-TEST-RUNNER gap (e3a17189): resume is where an agent
                # decides what state the work is in. A WO already verified by a
                # review that never ran a test must not be surfaced as plainly
                # certified — the same silence-removal as the unverified-risk ledger
                # and the main-CI advisory next to it.
                try:
                    from core.gates.merge_readiness import work_order_execution_caveat

                    _exec_caveat = work_order_execution_caveat(
                        wo_row["work_order_id"], db_path=db_path
                    )
                    if _exec_caveat:
                        wo_info["test_execution_warning"] = _exec_caveat
                except Exception:
                    pass  # advisory only — never break orientation

            if proj["status"] == "paused":
                next_action = (
                    f"Project is paused (it is registered; do not re-register). "
                    f"Activate it with: ds project set-active {pid}. "
                    f"Then: {next_action}"
                )

            result_projects.append(
                {
                    "project_id": pid,
                    "name": proj["name"],
                    "status": proj["status"],
                    "next_work_order": wo_info,
                    # WO-WO-LIFECYCLE-SURFACE: the whole ready set, so switching work
                    # orders or milestones is visible rather than merely possible. The
                    # capability already existed — 8 work orders are in_progress right
                    # now — but nothing surfaced it, so it read as unavailable.
                    "ready_set": ready_work_orders(
                        conn, pid, project_root=_project_root_for(conn, pid)
                    ),
                    "next_action": next_action,
                    "unverified_risks": _unverified_for(pid),
                }
            )

    return {
        "ok": True,
        "projects": result_projects,
        "bypass_summary": bypass_summary,
        "main_ci": main_ci,
        **cwd_fields,
    }


def fit_check_work_order(
    *,
    work_title: str,
    work_description: str = "",
    project_id: str | None = None,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    """Fit-check proposed work against a project's open milestones (Attribution Coherence).

    Read-only wrapper over ``core.projects.milestone_fit.candidate_milestones_for_work`` that
    the attribution flow calls BEFORE binding a new work order to a milestone. It surfaces the
    project's open milestones + their descriptions + a deterministic fit signal so the agent can
    stop-and-ask instead of auto-filing work into whatever milestone happens to be active. When
    ``project_id`` is omitted the globally-active project is used.

    Returns ``candidate_milestones_for_work``'s payload with ``ok: True`` on success, or
    ``{"ok": False, "error": ...}`` when no project can be resolved.
    """
    from core.projects.milestone_fit import candidate_milestones_for_work

    db_path = _require_db(source_root, dream_studio_home)
    if project_id is None:
        with _connect(db_path) as conn:
            row = conn.execute(
                "SELECT project_id FROM business_projects WHERE status = 'active'"
            ).fetchone()
        if row is None:
            return {
                "ok": False,
                "error": "no active project; pass project_id explicitly or set one active",
            }
        project_id = row["project_id"]

    payload = candidate_milestones_for_work(
        project_id, work_title, work_description, db_path=db_path
    )
    return {"ok": True, **payload}
