"""The curated MCP tool registry — projections over Dream Studio authority: read tools
open to any authenticated caller, mutating tools gated by a named capability.

WHY CURATED, NOT THE WHOLE CLI. `ds` exposes commands with no confirmation step by
design (an operator at a terminal is the confirmation) -- `uninstall --purge-state`,
migration execution, `review --record`, anything that mutates SQLite authority or the
filesystem. An MCP client calling this server over the network is not a terminal an
operator is watching, so the reads (project/work-order state, review status, skills,
memory, health) are open to any authenticated caller and every write below declares a
capability. Grow it from real usage, not by mirroring the CLI surface wholesale.

A tool that mutates authority state does not get a free pass into this list just
because it declares a `required_capability` -- see `Tool.required_capability` below
and `integrations.mcp.auth.KNOWN_CAPABILITIES`. Declaring a capability is necessary,
never sufficient; it still needs the same deliberate review every tool here gets.

WHY PURE FUNCTIONS, NOT A CHILD PROCESS. Every tool here calls straight into the
same `core.*` query functions the CLI itself calls (see interfaces/cli/commands/*.py)
-- never by shelling out to `ds` as a separate process. That keeps this server in
the same process, honors the same `source_root`/`dream_studio_home` resolution the
CLI uses, and avoids a second, drifting way to invoke Dream Studio.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from core.config.paths import code_root
from core.work_orders.type_registry import (
    PackManifestError,
    builtin_work_order_type_names,
    work_order_type_names,
)

from .auth import Identity

#: The code root (checkout or installed app), never a guess from this file's location.
REPO_ROOT = code_root()


@dataclass(frozen=True)
class CallContext:
    """What the SERVER binds to a call; a client has no way to name any of it.

    A handler receives this as its one positional-only parameter and its client-supplied
    arguments as keywords, and the keywords are exactly the properties of its advertised
    ``input_schema`` -- `server._handle_tools_call` validates them against that schema (unknown
    names refused) before the handler is reached. So the Dream Studio home a call reads or
    writes is the one the server was started with, and the identity it is attributed to is the
    one that authenticated: neither can arrive as an argument, because neither is a parameter
    a client's arguments can fill. `tests/unit/integrations/test_mcp_tool_arguments_guard.py`
    fails if a handler grows a parameter the schema does not advertise, or an
    authority-selecting one that it does.
    """

    #: The home `ds mcp serve` was started with; None means the default resolution (the
    #: environment, then the user's home), exactly as for the CLI.
    dream_studio_home: Path | None
    #: Who authenticated; None only for a direct/internal call that never did.
    identity: Identity | None = None

    @property
    def identity_name(self) -> str:
        if self.identity is None:
            raise PermissionError("this tool is attributed to an identity and none authenticated")
        return self.identity.name


_LOG = logging.getLogger("dream_studio.mcp.tools")
_LOGGED_MANIFEST_FAILURES: set[str] = set()


def _log_manifest_failure(detail: str) -> None:
    """The full loader message, to the server log, once per distinct message (bounded)."""
    if detail in _LOGGED_MANIFEST_FAILURES:
        return
    if len(_LOGGED_MANIFEST_FAILURES) >= 16:
        _LOGGED_MANIFEST_FAILURES.clear()
    _LOGGED_MANIFEST_FAILURES.add(detail)
    _LOG.warning("work-order types declared by packs are unavailable: %s", detail)


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    #: ``handler(ctx: CallContext, /, **arguments)``: `ctx` is bound by the server, and the
    #: keyword parameters are exactly the properties of `input_schema` (nothing else, and no
    #: ``**kwargs``) -- a standing test enforces both.
    handler: Callable[..., Any]
    #: None (most tools below) means read-only: reachable by the root token or any
    #: authenticated named client, regardless of that client's own granted
    #: capabilities -- capabilities only ever gate a tool that declares one. A non-None
    #: value must be a member of integrations.mcp.auth.KNOWN_CAPABILITIES (enforced by
    #: a standing test in test_mcp_server.py, not at construction here -- this dataclass
    #: has no reason to validate against that set itself).
    required_capability: str | None = None
    #: Property name -> a callable returning that property's CURRENT enum. `input_schema` is
    #: built once at import, so an enum that can change afterwards (the work-order types a
    #: pack declares) is left out of it and supplied here; `schema()` is the schema as of now.
    live_enums: dict[str, Callable[[], list[str]]] | None = None

    def schema(self) -> dict[str, Any]:
        """`input_schema` with each live enum filled in as it stands now. What tools/list
        advertises; anything validating arguments against a schema must read this."""
        if not self.live_enums:
            return self.input_schema
        schema = copy.deepcopy(self.input_schema)
        for prop, current in self.live_enums.items():
            node = schema["properties"][prop]
            try:
                node["enum"] = list(current())
            except PackManifestError as exc:
                # A pack manifest that does not load must not take tool DISCOVERY down with it
                # (this is what `tools/list` calls, and an unhandled error here was a bare HTTP
                # 500). Advertise the built-in types and say why the pack's are missing, in a
                # fixed vocabulary: a client is shown the file's NAME and a one-word reason,
                # never the absolute path or the parser's text, which stay in the server log.
                # Every other tool carries on; a call that needs the full set fails in the
                # handler as a JSON-RPC tool error.
                _log_manifest_failure(str(exc))
                node["enum"] = list(builtin_work_order_type_names())
                node["description"] = (
                    f"{node.get('description', '')} UNAVAILABLE: types declared by packs are not"
                    f" listed because the catalog manifest does not load ({exc.kind});"
                    " the server log and"
                    " `ds doctor` have the detail."
                ).strip()
        return schema


def _project_list(ctx: CallContext, /, *, status_filter: str = "active") -> Any:
    from core.projects.queries import get_project_list

    return get_project_list(
        status_filter=status_filter, source_root=REPO_ROOT, dream_studio_home=ctx.dream_studio_home
    )


def _project_state(ctx: CallContext, /) -> Any:
    from core.projects.queries import get_project_state

    return get_project_state(source_root=REPO_ROOT, dream_studio_home=ctx.dream_studio_home)


def _project_status(ctx: CallContext, /, *, project_id: str) -> Any:
    from core.projects.queries import get_project_status

    return get_project_status(
        project_id=project_id, source_root=REPO_ROOT, dream_studio_home=ctx.dream_studio_home
    )


def _project_create(
    ctx: CallContext,
    /,
    *,
    name: str,
    description: str = "",
    project_path: str | None = None,
) -> Any:
    from core.projects.mutations_register import register_project

    result = register_project(
        name=name,
        description=description,
        project_path=Path(project_path) if project_path else None,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
    )
    # register_project does a bare INSERT, no CanonicalEventEnvelope/trace to extend
    # the way create_work_order/close_work_order have -- attribution lives only in
    # this response, the same "once, to the caller" shape ds_review_dispatch's
    # dispatched_by already uses for a function with no persisted trace of its own.
    result["registered_by"] = ctx.identity_name
    return result


def _milestone_create(
    ctx: CallContext,
    /,
    *,
    project_id: str,
    title: str,
    description: str,
    order_index: int = 0,
) -> Any:
    from core.milestones.mutations import create_milestone

    return create_milestone(
        project_id=project_id,
        title=title,
        description=description,
        order_index=order_index,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
        actor=ctx.identity_name,
    )


def _work_order_list(
    ctx: CallContext,
    /,
    *,
    project_id: str | None = None,
    status_filter: str | None = None,
) -> Any:
    from core.work_orders.queries import list_work_orders

    return list_work_orders(
        project_id=project_id,
        status_filter=status_filter,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
    )


def _work_order_tasks(ctx: CallContext, /, *, work_order_id: str) -> Any:
    from core.work_orders.queries import list_tasks

    return list_tasks(
        work_order_id=work_order_id, source_root=REPO_ROOT, dream_studio_home=ctx.dream_studio_home
    )


def _gate_check(ctx: CallContext, /, *, work_order_id: str) -> Any:
    """The close-gate preview, in its NON-EXECUTING form only.

    Calls ``check_close_gates(run_checks=False)`` and nothing else. The executing form runs a
    work order's TEST-CHECKs as subprocesses, sends its API-CHECKs to the projections app and
    writes events, so it is never reachable from a tool with no capability -- and there is no
    tool here that runs it. A gate part that needed execution comes back as ``not_run``,
    distinct from ``pass`` and ``fail``.

    ``read_planning_dir=False``: seven gates read ``.planning/work-orders/<id>/`` on disk
    (``spec_approved``, ``design_critique``, ``game_validate``, ``anti_slop_passed``,
    ``independent_review_passed``, and the on-disk fallback of the artifact gates). The CLI
    reads its working directory's ``.planning``; this server has no project directory, and
    pointing it at the code root or at wherever ``ds mcp serve`` was launched would report
    "not found" -- a FAIL -- for work orders that pass with the right directory. So those
    gates report ``not_run`` instead. The project's recorded path is deliberately not used:
    ``project:create`` lets a client record any path, and reading one chosen by a client
    would make the preview a file-existence oracle for the server's disk. An id that names
    no work order is refused (by the database lookup, before any path is built from it).
    """
    from core.work_orders.close_main import check_close_gates

    result = check_close_gates(
        work_order_id=work_order_id,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
        run_checks=False,
        read_planning_dir=False,
    )
    if not result.get("ok"):
        raise ValueError(str(result.get("error") or f"no work order {work_order_id!r}"))
    return result


def _require_work_order(work_order_id: str, db_path: Path) -> None:
    """Raise if `work_order_id` names no work order at all.

    `review_status()`/`open_findings()` on an unknown id return the SAME shape as a
    real, not-yet-dispatched one ("no review has been dispatched", zero findings) --
    a caller cannot tell "this id is wrong" from "this id is real but unreviewed".
    `ds review --status` already distinguishes the two (interfaces/cli/commands/
    review.py's `_show_status`); this mirrors it so the MCP tool doesn't quietly
    hand back a misleadingly clean status for a typo'd id.
    """
    from core.work_orders.review_answers import work_order_project

    if work_order_project(work_order_id, db_path=db_path) is None:
        raise ValueError(f"no work order {work_order_id!r}")


def _review_status(ctx: CallContext, /, *, work_order_id: str) -> Any:
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.review_answers import review_status

    paths = resolve_installed_runtime_paths(
        source_root=REPO_ROOT, dream_studio_home=ctx.dream_studio_home
    )
    _require_work_order(work_order_id, paths.sqlite_path)
    return review_status(work_order_id, db_path=paths.sqlite_path)


def _review_findings(ctx: CallContext, /, *, work_order_id: str) -> Any:
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.review_answers import open_findings

    paths = resolve_installed_runtime_paths(
        source_root=REPO_ROOT, dream_studio_home=ctx.dream_studio_home
    )
    _require_work_order(work_order_id, paths.sqlite_path)
    return {"open_findings": open_findings(work_order_id, db_path=paths.sqlite_path)}


def _review_dispatch(
    ctx: CallContext,
    /,
    *,
    work_order_id: str,
    force_new_round: bool = False,
) -> Any:
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.review_answers import dispatch_review_round

    paths = resolve_installed_runtime_paths(
        source_root=REPO_ROOT, dream_studio_home=ctx.dream_studio_home
    )
    doc = dispatch_review_round(
        work_order_id,
        repo_root=REPO_ROOT,
        db_path=paths.sqlite_path,
        force_new_round=force_new_round,
    )
    # NOT PERSISTED -- dispatch_review_round's own stored artifact carries no actor
    # field (it predates that concept; see mutations.py's trace.mcp_client for the
    # established shape, not yet extended here). This is visible only in the response
    # handed back to whichever identity called this tool -- the same "once, to the
    # caller" reach every other value in this dict already has.
    doc["dispatched_by"] = ctx.identity_name
    return doc


def _review_run(
    ctx: CallContext,
    /,
    *,
    work_order_id: str,
    command: str,
) -> Any:
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.review_answers import run_review_command

    paths = resolve_installed_runtime_paths(
        source_root=REPO_ROOT, dream_studio_home=ctx.dream_studio_home
    )
    result = run_review_command(work_order_id, command, db_path=paths.sqlite_path)
    result["run_by"] = ctx.identity_name
    return result


def _review_record(
    ctx: CallContext,
    /,
    *,
    work_order_id: str,
    reviewer: str,
    credential: str,
    answers: list[dict[str, Any]],
) -> Any:
    """The recording door. `ctx.identity` is the MCP caller's own identity (what
    `review:record` gates); `reviewer`/`credential` are a SEPARATE, narrower claim --
    which named reviewer this submission is FOR, proved by record_answers' own
    per-reviewer credential check. An MCP client holding review:record can call this
    for any reviewer whose credential it happens to hold; it does not receive
    credentials it was never given (only ds_review_dispatch's caller ever sees
    those) -- the mutual-exclusion rule in the contract is what keeps the two
    separate identities apart.
    """
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.review_answers import record_answers

    paths = resolve_installed_runtime_paths(
        source_root=REPO_ROOT, dream_studio_home=ctx.dream_studio_home
    )
    result = record_answers(
        work_order_id,
        reviewer,
        answers,
        db_path=paths.sqlite_path,
        project_root=REPO_ROOT,
        credential=credential,
    )
    result["recorded_by"] = ctx.identity_name
    return result


def _work_order_start(
    ctx: CallContext,
    /,
    *,
    work_order_id: str,
    accept_no_brief: bool = False,
    in_sequence: bool = False,
    accept_structure: str | None = None,
) -> Any:
    """The other missing phase move: created -> in_progress. Without it, a work order
    made over MCP sat at 'created' forever -- ds_work_order_task_start moves a TASK,
    not the work order, and ds_work_order_advance only ever accepts in_review/pushed/
    ci_issues (the phases AFTER in_progress). No stdin y/N here, unlike the CLI's own
    wrapper around this same function: there is no terminal on the other end of an MCP
    call to prompt. A UI-typed work order with no locked design brief refuses with
    requires_brief_confirmation=true instead of silently proceeding or silently
    blocking; the caller re-calls with accept_no_brief=true once it has actually
    confirmed that's acceptable, the same contract core.work_orders.start's own
    docstring already asks of any non-terminal (skill, workflow, hook) caller."""
    from core.work_orders.start import start_work_order

    return start_work_order(
        work_order_id=work_order_id,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
        accept_no_brief=accept_no_brief,
        in_sequence=in_sequence,
        accept_structure=accept_structure,
        actor=ctx.identity_name,
    )


def _work_order_task_start(
    ctx: CallContext,
    /,
    *,
    work_order_id: str,
    task_id: str,
) -> Any:
    from core.work_orders.mutations import start_task

    return start_task(
        work_order_id=work_order_id,
        task_id=task_id,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
        actor=ctx.identity_name,
    )


def _work_order_task_done(
    ctx: CallContext,
    /,
    *,
    work_order_id: str,
    task_id: str,
) -> Any:
    from core.work_orders.mutations import mark_task_done

    return mark_task_done(
        work_order_id=work_order_id,
        task_id=task_id,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
        actor=ctx.identity_name,
    )


def _work_order_create(
    ctx: CallContext,
    /,
    *,
    project_id: str,
    milestone_id: str,
    title: str,
    description: str,
    work_order_type: str | None = None,
    priority: str | None = None,
    originating_symptom: str | None = None,
    module_boundary: str | None = None,
) -> Any:
    from core.work_orders.mutations import DEFAULT_WORK_ORDER_PRIORITY, create_work_order

    return create_work_order(
        project_id=project_id,
        milestone_id=milestone_id,
        title=title,
        description=description,
        work_order_type=work_order_type,
        priority=priority or DEFAULT_WORK_ORDER_PRIORITY,
        originating_symptom=originating_symptom,
        module_boundary=module_boundary,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
        actor=ctx.identity_name,
    )


def _work_order_add_task(
    ctx: CallContext,
    /,
    *,
    work_order_id: str,
    title: str,
    description: str = "",
    acceptance_criteria: str | None = None,
    why: str | None = None,
    project_id: str | None = None,
) -> Any:
    """The missing half of ds_work_order_create: a work order created over MCP has no
    tasks, task_start is what moves created -> in_progress, and nothing else can seed
    one -- so without this, an MCP-created work order can be dispatched for review but
    can never leave 'created', and so can never close. Runs the SAME admission
    (Warden + Surveyor + Herald) the CLI's own `ds work-order add-task` does -- see
    core.work_orders.mutations.add_task, the one door both reach."""
    from core.work_orders.mutations import add_task

    return add_task(
        work_order_id=work_order_id,
        title=title,
        description=description,
        acceptance_criteria=acceptance_criteria,
        why=why,
        project_id=project_id,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
        actor=ctx.identity_name,
    )


def _work_order_close(
    ctx: CallContext,
    /,
    *,
    work_order_id: str,
) -> Any:
    """Never exposes force or skip_verify -- both bypass this work order's own
    close gates, and there is no watched terminal on the other end of an MCP call
    to ask "which gates should be skipped, yes?" the way an interactive operator
    would be. A gate failure over MCP comes back as the same
    {"ok": False, "error": "Gate check failed", "failures": [...]} a CLI caller
    gets with neither flag set -- never silently waived."""
    from core.work_orders.close_main import close_work_order

    return close_work_order(
        work_order_id=work_order_id,
        force=False,
        skip_verify=False,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
        actor=ctx.identity_name,
    )


def _work_order_advance(
    ctx: CallContext,
    /,
    *,
    work_order_id: str,
    to: str,
    note: str | None = None,
) -> Any:
    """The other half of ds_work_order_close: `to="pushed"`/`"ci_issues"` are the only
    phases close() accepts from, and nothing upstream of this tool could ever move a
    work order into either one. `to="in_review"` is included too since it is the same
    one `advance_work_order` function and the step before pushed on the only path
    there -- not a judgment call split across three tools for one transition."""
    from core.work_orders.mutations import advance_work_order

    return advance_work_order(
        work_order_id=work_order_id,
        to=to,
        note=note,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
        actor=ctx.identity_name,
    )


def _work_order_board_change(
    ctx: CallContext,
    /,
    *,
    project_id: str,
    work_order_id: str,
    action: str,
    expected_status: str,
    expected_updated_at: str,
    request_id: str,
    value: str = "",
) -> Any:
    from core.work_orders.board_changes import board_change

    return board_change(
        project_id=project_id,
        work_order_id=work_order_id,
        action=action,
        expected_status=expected_status,
        expected_updated_at=expected_updated_at,
        request_id=request_id,
        value=value,
        caller=ctx.identity_name,
        source_root=REPO_ROOT,
        dream_studio_home=ctx.dream_studio_home,
    )


def _skill_list(ctx: CallContext, /, *, pack_filter: str | None = None) -> Any:
    from core.skills.queries import list_skills

    return list_skills(
        pack_filter=pack_filter, source_root=REPO_ROOT, dream_studio_home=ctx.dream_studio_home
    )


def _doctor(ctx: CallContext, /) -> Any:
    from core.health.doctor_main import run_doctor_checks

    return run_doctor_checks(
        source_root=REPO_ROOT, dream_studio_home=ctx.dream_studio_home, fix=False
    )


def _memory_query(
    ctx: CallContext,
    /,
    *,
    text: str | None = None,
    category: str | None = None,
    tags: list[str] | None = None,
    limit: int = 10,
) -> Any:
    from core.config.paths import home_dir
    from core.memory.store_shared import MemoryQuery
    from core.memory.store_main import MemoryStore

    home = ctx.dream_studio_home or home_dir()
    db_path = home / "state" / "studio.db"
    store = MemoryStore(db_path=str(db_path))
    query = MemoryQuery(text=text, category=category, tags=tags, limit=limit)
    results = store.retrieve(query)
    return {
        "results": [
            {
                "memory_id": getattr(r, "memory_id", None),
                "content": getattr(r, "content", None),
                "category": getattr(r, "category", None),
                "importance": getattr(r, "importance", None),
                "relevance_score": getattr(r, "relevance_score", None),
            }
            for r in results
        ]
    }


TOOLS: list[Tool] = [
    Tool(
        name="ds_project_list",
        description=(
            "List Dream Studio projects. Read-only. Returns project id, name, status, "
            "and path for each project matching the status filter."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "status_filter": {
                    "type": "string",
                    "description": "One of active, paused, completed, archived, all. Default active.",
                }
            },
        },
        handler=_project_list,
    ),
    Tool(
        name="ds_project_state",
        description=(
            "Single-query snapshot of where work stands: the active project, the next "
            "open work order, which gates are open, and recorded gotchas. Read-only."
        ),
        input_schema={"type": "object", "additionalProperties": False, "properties": {}},
        handler=_project_state,
    ),
    Tool(
        name="ds_project_status",
        description="Detailed status for one project by id. Read-only.",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {"project_id": {"type": "string"}},
            "required": ["project_id"],
        },
        handler=_project_status,
    ),
    Tool(
        name="ds_project_create",
        description=(
            "Register a new project (status 'active'). Idempotent: registering the "
            "same project_path twice returns the existing project rather than "
            "creating a duplicate. Requires project:create."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "name": {"type": "string"},
                "description": {"type": "string"},
                "project_path": {
                    "type": "string",
                    "description": (
                        "A path on the machine this MCP server runs on. When given, a "
                        ".dream-studio-project marker is written there so the CWD "
                        "resolver can attribute token events."
                    ),
                },
            },
            "required": ["name"],
        },
        handler=_project_create,
        required_capability="project:create",
    ),
    Tool(
        name="ds_milestone_create",
        description=(
            "Create a milestone under an existing project -- the thing work orders "
            "file under; ds_work_order_create requires a milestone_id and does not "
            "create one itself. description must say what the milestone is for and "
            "delivers (at least 50 characters): every work order beneath it derives "
            "its own goal from this prompt, the same floor ds_work_order_create's own "
            "description holds. Requires milestone:create. The calling client's name "
            "is recorded on the emitted event's trace."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "project_id": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "order_index": {"type": "integer", "description": "Sequence hint (advisory)."},
            },
            "required": ["project_id", "title", "description"],
        },
        handler=_milestone_create,
        required_capability="milestone:create",
    ),
    Tool(
        name="ds_work_order_list",
        description=(
            "List work orders, optionally filtered by project and/or status "
            "(open, in_progress, in_review, pushed, blocked, closed). Read-only."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "project_id": {"type": "string"},
                "status_filter": {"type": "string"},
            },
        },
        handler=_work_order_list,
    ),
    Tool(
        name="ds_work_order_tasks",
        description="List the tasks under one work order by id. Read-only.",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {"work_order_id": {"type": "string"}},
            "required": ["work_order_id"],
        },
        handler=_work_order_tasks,
    ),
    Tool(
        name="ds_gate_check",
        description=(
            "Preview a work order's close gates WITHOUT running anything. Read-only: starts "
            "no subprocess, sends no request, writes no event, opens the authority read-only "
            "and evaluates no authored query. Each gate comes back as pass, fail or not_run. "
            "not_run, with the reason, is a gate part that was not evaluated: any "
            "SQL-CHECK, TEST-CHECK or API-CHECK acceptance criterion, the git comparison "
            "behind a stale-artifact check, and every gate that reads a .planning file from "
            "disk (spec_approved, design_critique, game_validate, anti_slop_passed, "
            "independent_review_passed, or an artifact absent from the authority) because "
            "this server has no project directory to read it from. It is never reported "
            "as passed, and never as failed for a file that could not be looked for. "
            "overall is fail if "
            "anything objects, else not_run if anything went unevaluated, else pass; "
            "gates_pass is true only for pass. This is NOT a closability verdict: closing "
            "also enforces tasks_done, the originating-symptom re-run, the default-on "
            "independent_review, lane_review, dashboard_truth and a green main, which this "
            "preview does not evaluate. Running the checks is a CLI-only operation."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {"work_order_id": {"type": "string"}},
            "required": ["work_order_id"],
        },
        handler=_gate_check,
    ),
    Tool(
        name="ds_work_order_start",
        description=(
            "Move a work order from created to in_progress: writes context.md, "
            "records the delivery-boundary start commit, emits work_order.started. "
            "The other half of ds_work_order_advance -- that tool only accepts "
            "in_review/pushed/ci_issues, so nothing else moves a work order out of "
            "'created'. Refuses a UI-typed work order with no locked design brief "
            "(requires_brief_confirmation: true) unless accept_no_brief is set -- "
            "there is no terminal on the other end of an MCP call to prompt the way "
            "the CLI's own y/N does, so confirm first, then set it explicitly. Also "
            "refuses an unmet declared dependency, and (with in_sequence) an earlier-"
            "sequence work order in the same milestone that is not yet closed. "
            "Requires work_order:start. The calling client's name is recorded on the "
            "emitted event's trace."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "work_order_id": {"type": "string"},
                "accept_no_brief": {
                    "type": "boolean",
                    "description": (
                        "Proceed despite a UI-typed work order having no locked design"
                        " brief. Only after you've actually confirmed that's"
                        " acceptable -- this tool has no way to ask on its own."
                    ),
                },
                "in_sequence": {
                    "type": "boolean",
                    "description": (
                        "Refuse (ok: false) if earlier-sequence work orders in the same"
                        " milestone are not yet closed, instead of a soft warning."
                    ),
                },
                "accept_structure": {
                    "type": "string",
                    "description": (
                        "Reason this work order is correctly sized despite breaking a"
                        " structural invariant (fewer than 2 tasks, or no sibling in its"
                        " milestone)."
                    ),
                },
            },
            "required": ["work_order_id"],
        },
        handler=_work_order_start,
        required_capability="work_order:start",
    ),
    Tool(
        name="ds_work_order_task_start",
        description=(
            "Move a task from created to in_progress. A claim, not a lock -- starting "
            "an already-started task is not an error. Requires work_order:task_mutate. "
            "The calling client's name is recorded on the emitted event's trace."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "work_order_id": {"type": "string"},
                "task_id": {"type": "string"},
            },
            "required": ["work_order_id", "task_id"],
        },
        handler=_work_order_task_start,
        required_capability="work_order:task_mutate",
    ),
    Tool(
        name="ds_work_order_task_done",
        description=(
            "Mark a task complete. Requires work_order:task_mutate. The calling "
            "client's name is recorded on the emitted event's trace."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "work_order_id": {"type": "string"},
                "task_id": {"type": "string"},
            },
            "required": ["work_order_id", "task_id"],
        },
        handler=_work_order_task_done,
        required_capability="work_order:task_mutate",
    ),
    Tool(
        name="ds_work_order_create",
        description=(
            "Create a work order under an existing project and milestone. Requires "
            "both to already exist (returns a clear error naming which one doesn't) "
            "-- this tool does not create either. description must describe what is "
            "being done and why (a floor, not a rubric); module_boundary is composed "
            "into it so edit attribution has a boundary to match. Requires "
            "work_order:create. The calling client's name is recorded on the "
            "emitted event's trace."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "project_id": {"type": "string"},
                "milestone_id": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "work_order_type": {
                    "type": "string",
                    # The enum is supplied by `live_enums` below, read from the type
                    # registry when the tool is listed rather than when this module is
                    # imported, so a type a pack declares is advertised.
                    "description": (
                        "Refused if not one of these -- checked here, not just later"
                        " when ds_work_order_start looks it up (the gap this enum"
                        " exists to close)."
                    ),
                },
                "priority": {"type": "string", "description": "Default 'normal'."},
                "originating_symptom": {"type": "string"},
                "module_boundary": {
                    "type": "string",
                    "description": "Comma-separated paths this work order owns.",
                },
            },
            "required": ["project_id", "milestone_id", "title", "description"],
        },
        handler=_work_order_create,
        required_capability="work_order:create",
        live_enums={"work_order_type": lambda: list(work_order_type_names())},
    ),
    Tool(
        name="ds_work_order_add_task",
        description=(
            "Add a task to a work order -- the round table's SAME full admission "
            "(Warden + Surveyor + Herald) the CLI's own `ds work-order add-task` runs, "
            "not a thinner MCP-only gate. A task needs an executable acceptance_criteria "
            "(TEST-CHECK/SQL-CHECK/API-CHECK naming something that exists) or a "
            "why declaring (20+ characters) why no check could ever decide it -- "
            "refused otherwise, naming which seat raised it. task_start is what moves "
            "a work order created -> in_progress, and task_start needs a task to exist: "
            "a work order with no tasks can be dispatched for review but can never "
            "leave 'created'. project_id is only needed when the work order has not "
            "projected yet (returns a clear error asking for it); otherwise it is read "
            "from the work order row. Requires work_order:add_task. The calling "
            "client's name is recorded on the emitted event's trace."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "work_order_id": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "acceptance_criteria": {
                    "type": "string",
                    "description": "TEST-CHECK: <path>::<node> / SQL-CHECK / API-CHECK.",
                },
                "why": {
                    "type": "string",
                    "description": (
                        "20+ characters declaring why no executable check could ever"
                        " decide this task. Required when acceptance_criteria is"
                        " omitted; the task is refused without one of the two."
                    ),
                },
                "project_id": {"type": "string"},
            },
            "required": ["work_order_id", "title"],
        },
        handler=_work_order_add_task,
        required_capability="work_order:add_task",
    ),
    Tool(
        name="ds_work_order_close",
        description=(
            "Close a work order: evaluate its close gates, mutate status to "
            "'closed', emit events. Only from phase 'pushed' or 'ci_issues' -- "
            "refuses from any other phase. Never bypasses a gate: force and "
            "skip_verify are not exposed here, so a gate failure comes back as the "
            "same refusal a CLI caller gets with neither flag set, never silently "
            "waived. Requires work_order:close."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {"work_order_id": {"type": "string"}},
            "required": ["work_order_id"],
        },
        handler=_work_order_close,
        required_capability="work_order:close",
    ),
    Tool(
        name="ds_work_order_advance",
        description=(
            "Move a work order to 'in_review', 'pushed', or 'ci_issues' -- the other "
            "half of ds_work_order_close: close only accepts 'pushed' or 'ci_issues', "
            "and nothing else moves a work order into either one. Refuses out-of-order "
            "phase moves (phases run created -> in_progress -> in_review -> pushed -> "
            "ci_issues -> closed) and refuses 'pushed' while the review still holds the "
            "work order (no dispatch, an unanswered lane, or an open finding -- see "
            "ds_review_status). Requires work_order:advance. The calling client's name "
            "is recorded on the emitted event's trace."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "work_order_id": {"type": "string"},
                "to": {"type": "string", "enum": ["in_review", "pushed", "ci_issues"]},
                "note": {
                    "type": "string",
                    "description": "What is being handed over, or the PR/run this refers to.",
                },
            },
            "required": ["work_order_id", "to"],
        },
        handler=_work_order_advance,
        required_capability="work_order:advance",
    ),
    Tool(
        name="ds_work_order_board_mutate",
        description=(
            "Change an existing work order from an external Board. Checks project scope and "
            "the caller's status/version under one write transaction, applies the normal "
            "lifecycle rules, records caller and request id, and reads the result back. "
            "The value is a block reason, sequence order, dependency id, or review note "
            "depending on action. Requires work_order:board_change."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "project_id": {"type": "string"},
                "work_order_id": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": [
                        "review",
                        "pushed",
                        "block",
                        "unblock",
                        "set_order",
                        "add_dep",
                        "remove_dep",
                    ],
                },
                "expected_status": {"type": "string"},
                "expected_updated_at": {"type": "string"},
                "request_id": {"type": "string"},
                "value": {"type": "string"},
            },
            "required": [
                "project_id",
                "work_order_id",
                "action",
                "expected_status",
                "expected_updated_at",
                "request_id",
            ],
        },
        handler=_work_order_board_change,
        required_capability="work_order:board_change",
    ),
    Tool(
        name="ds_review_status",
        description=(
            "Whether a work order's review still blocks it: no dispatch, an "
            "unanswered lane, or an open finding. Read-only."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {"work_order_id": {"type": "string"}},
            "required": ["work_order_id"],
        },
        handler=_review_status,
    ),
    Tool(
        name="ds_review_findings",
        description="Open review findings for a work order. Read-only.",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {"work_order_id": {"type": "string"}},
            "required": ["work_order_id"],
        },
        handler=_review_findings,
    ),
    Tool(
        name="ds_review_dispatch",
        description=(
            "Convene the round table against HEAD of the work order's OWN project "
            "(core.work_orders.project_roots resolves it from project_path -- never "
            "Dream Studio's own tree, even when this server runs from a Dream Studio "
            "checkout), build the lane's Docker image from that commit, and record a "
            "new dispatch round -- issuing every named reviewer a one-time "
            "credential, returned once in this call's own response. Refuses clearly "
            "if the work order's project has no resolvable, git-backed root rather "
            "than building a container with the wrong code in it. Requires "
            "review:dispatch. The calling identity becomes the round's chair: it is "
            "the only identity that ever sees these credentials, and MUST NOT also "
            "hold review:record (refused at client-provisioning time, not here -- see "
            "integrations.mcp.auth.add_client). The Docker image build alone can take "
            "minutes -- set a generous read timeout on this call specifically, or a "
            "client that gives up and retries will land on the idempotent path below "
            "rather than actually failing. IDEMPOTENT ON THE COMMIT: calling this again "
            "for a work order already dispatched at the same HEAD returns that round's "
            "metadata unchanged (`already_dispatched: true`, empty `credentials` -- a "
            "credential is shown once, at its own round's original dispatch, and "
            "cannot be reissued) rather than building a second image and stacking a "
            "new round -- exactly what a retried timeout used to do before this "
            "existed. Pass force_new_round=true for a genuinely fresh round (and fresh "
            "credentials) at the same commit."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "work_order_id": {"type": "string"},
                "force_new_round": {
                    "type": "boolean",
                    "description": (
                        "Dispatch a new round even if this work order was already"
                        " dispatched at the current HEAD. Default false."
                    ),
                },
            },
            "required": ["work_order_id"],
        },
        handler=_review_dispatch,
        required_capability="review:dispatch",
    ),
    Tool(
        name="ds_review_run",
        description=(
            "Run one shell command in the dispatched lane's Docker container (network "
            "isolated, no host mounts, built from the reviewed commit) and return its "
            "exit code and output. Requires review:run. UNCREDENTIALED: unlike "
            "ds_review_record, this does not check which reviewer is asking -- it is "
            "scoped only to 'a dispatch exists for this work order', not to being one "
            "of its named reviewers, so a client holding this capability can run "
            "commands against every dispatched work order at once. Weigh that "
            "independently when deciding who gets it; it is not lessened by the "
            "dispatch/record mutual-exclusion rule, which this capability sits outside."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "work_order_id": {"type": "string"},
                "command": {"type": "string"},
            },
            "required": ["work_order_id", "command"],
        },
        handler=_review_run,
        required_capability="review:run",
    ),
    Tool(
        name="ds_review_record",
        description=(
            "The recording door: submit one reviewer's answers for the current "
            "dispatch round. Every pass/finding must carry a reproduction (command + "
            "exit code); this re-runs it in a fresh container before accepting "
            "anything -- a reproduction that does not reproduce is refused, and "
            "Docker being unavailable refuses the whole submission. Requires "
            "review:record and the CREDENTIAL issued to `reviewer` at dispatch time "
            "(a separate, narrower check from the review:record capability itself: "
            "the capability says this MCP identity may call this tool at all, the "
            "credential says which specific reviewer the submission is FOR). MUST NOT "
            "be held by a client that also has review:dispatch (refused at "
            "client-provisioning time -- see integrations.mcp.auth.add_client)."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "work_order_id": {"type": "string"},
                "reviewer": {"type": "string"},
                "credential": {
                    "type": "string",
                    "description": "The credential issued to this reviewer by ds_review_dispatch.",
                },
                "answers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "lane": {"type": "string"},
                            "verdict": {
                                "type": "string",
                                "enum": ["pass", "finding", "cannot-tell"],
                            },
                            "reproduction": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "command": {"type": "string"},
                                    "exit_code": {"type": "integer"},
                                },
                            },
                            # The four method fields below are read by record_answers'
                            # lane-method checks (_method_gaps) and were never advertised;
                            # with the nested object closed they must be, or a lane that
                            # needs one could not submit it.
                            "counterfactual": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "command": {"type": "string"},
                                    "exit_code": {"type": "integer"},
                                },
                            },
                            "paired_sites": {"type": "array", "items": {"type": "string"}},
                            "docs_consulted": {"type": "array", "items": {"type": "string"}},
                            "citations_verified": {"type": "array", "items": {"type": "string"}},
                            "evidence": {"type": "string"},
                            "why": {"type": "string"},
                            "check": {"type": "string"},
                            "declare": {"type": "string"},
                            "resolves_with": {"type": "string"},
                            "environment_gap": {
                                "type": "string",
                                "description": (
                                    "What differs between the lane container this was"
                                    " reproduced in and where the change actually runs,"
                                    " that could hide a defect the reproduction can't"
                                    " surface. Optional; most lanes need it empty."
                                ),
                            },
                        },
                        "required": ["lane", "verdict"],
                    },
                },
            },
            "required": ["work_order_id", "reviewer", "credential", "answers"],
        },
        handler=_review_record,
        required_capability="review:record",
    ),
    Tool(
        name="ds_skill_list",
        description="List available skill packs and modes, optionally filtered by pack. Read-only.",
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {"pack_filter": {"type": "string"}},
        },
        handler=_skill_list,
    ),
    Tool(
        name="ds_doctor",
        description=(
            "Health check: skills, agents, hooks, and routing status for the Claude "
            "Code integration plane. Read-only (never runs with --fix)."
        ),
        input_schema={"type": "object", "additionalProperties": False, "properties": {}},
        handler=_doctor,
    ),
    Tool(
        name="ds_memory_query",
        description=(
            "Search recorded memory (lessons, gotchas, preferences) by text, category, "
            "or tags. Read-only."
        ),
        input_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "text": {"type": "string"},
                "category": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "limit": {"type": "integer", "description": "Default 10."},
            },
        },
        handler=_memory_query,
    ),
]

TOOLS_BY_NAME: dict[str, Tool] = {t.name: t for t in TOOLS}
