"""ds work-order command group — list/next/verify/executor/artifact/packet reads.

Split from interfaces/cli/commands/work_order.py (WO-GF-CLI-split). The
facade at interfaces/cli/commands/work_order.py re-exports this module's
private implementation helpers; interfaces/cli/commands/work_order_dispatch.py
holds the (unsplit) ``register()``/``dispatch()`` that route to them.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from core.work_orders.models import DEFAULT_WORK_ORDER_PRIORITY


def _work_order_executor(
    *,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Resolve and print the executor (model) for a WO — escalation-aware (T5).

    The autonomous execute-work-orders loop calls this to honor the escalation
    capability flag (route an escalated WO's retry to Opus); the manual path honors
    the same flag via start_work_order's ``executor`` field. Both consume
    ``escalation.resolve_executor`` so routing is identical on both surfaces.
    """
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.escalation import read_escalation, resolve_executor

    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    executor = resolve_executor(work_order_id, db_path=db_path)
    esc = read_escalation(work_order_id, db_path=db_path)
    result = {
        "ok": True,
        "work_order_id": work_order_id,
        "executor": executor,
        "escalated": bool(esc and (esc.get("escalation_level") or 0) >= 1),
        "escalation_level": (esc or {}).get("escalation_level", 0),
    }
    print(json.dumps(result, indent=2))
    return 0


def _work_order_artifact(
    *,
    work_order_id: str,
    kind: str,
    instance_key: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Print a WO ceremony/eval artifact stored in the authority (WO-FILESDB-C1).

    The operator/terminal read surface that replaces reading
    ``.planning/work-orders/<id>/*`` files — artifacts live in
    ``business_work_order_artifacts``, keyed by (work_order_id, kind, instance_key).
    """
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.artifacts import VALID_KINDS, get_wo_artifact

    if kind not in VALID_KINDS:
        print(
            f"Unknown artifact kind: {kind!r}. Valid: {', '.join(sorted(VALID_KINDS))}",
            file=sys.stderr,
        )
        return 1
    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    content = get_wo_artifact(work_order_id, kind, instance_key=instance_key, db_path=db_path)
    if content is None:
        label = f"{kind}" + (f" (instance={instance_key})" if instance_key else "")
        print(f"No {label} artifact stored for work order {work_order_id}", file=sys.stderr)
        return 1
    print(content)
    return 0


def _confirm_ratification(prompt: str) -> bool:
    """Ask the owner at a terminal. Isolated so a test can answer without a TTY."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    return input(prompt).strip() == "RATIFY"


def _work_order_store_artifact(
    *,
    work_order_id: str,
    kind: str,
    from_file: str | None,
    ratify: bool,
    ratified_by: str | None,
    base_ref: str | None,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Store a work order's security_scan or api_contract in a provenance envelope.

    security_scan is MEASURED here (the scanner runs in the work order's repository; no
    content is accepted); api_contract is the operator's text, and ratifying it needs the
    owner at a terminal. See core/work_orders/store_artifact.py.
    """
    import getpass

    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders import store_artifact
    from core.work_orders.verify_executor import resolve_project_root

    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    project_root = resolve_project_root(work_order_id, db_path)

    if kind == "security_scan":
        if from_file or ratify:
            result = {
                "ok": False,
                "error": "a security_scan is measured, not supplied: --from-file and"
                " --ratify do not apply to it",
            }
        else:
            result = store_artifact.store_security_scan(
                work_order_id, db_path=db_path, project_root=project_root, base_ref=base_ref
            )
    else:
        result = None
        content = ""
        if not from_file:
            result = {"ok": False, "error": "an api_contract needs --from-file <contract.md>"}
        else:
            try:
                content = Path(from_file).read_text(encoding="utf-8")
            except OSError as exc:
                result = {"ok": False, "error": f"cannot read {from_file}: {exc}"}
        who = ratified_by or getpass.getuser()
        if result is None and ratify:
            print(
                "Ratifying makes this contract the one the work order is held to. This stops"
                " an agent that skips the instruction; it is not a security boundary (a"
                " program running as you can supply a terminal)."
            )
            if not _confirm_ratification(
                f"Type RATIFY to ratify this contract for work order {work_order_id[:8]}"
                f" as {who}: "
            ):
                result = {
                    "ok": False,
                    "error": "ratification needs the owner at a terminal typing RATIFY;"
                    " nothing was stored",
                }
        if result is None:
            result = store_artifact.store_api_contract(
                work_order_id,
                content=content,
                db_path=db_path,
                project_root=project_root,
                ratify=ratify,
                ratified_by=who if ratify else None,
            )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") and result.get("verdict") != "FAIL" else 1


def _work_order_backfill_artifacts(
    *,
    planning_root: Path | None,
    source_root: Path,
    dream_studio_home: Path | None,
    dry_run: bool = False,
) -> int:
    """Recover ``.planning``-resident ceremony artifacts into the authority.

    ``backfill_wo_artifacts`` has existed since WO-FILESDB-P1 and had NO production
    caller -- only a test. That is why the recovery it performs never happened: measured
    2026-09-02, the live authority held 24 review verdicts while 170 sat in
    ``.planning/work-orders/``, 162 of them nowhere else. Every gate and surface that
    reads the authority (``ds project state``, the ``independent_review`` close gate)
    saw a work order with no verdict.

    Two separate defects produced that gap and both are fixed here: the artifact write
    was losing a lock race and reporting it as a missing table
    (WO-ARTIFACT-LOCK-FALLBACK / fd981a32), and the recovery path for what had already
    fallen through was unreachable. A repair function nobody can invoke is not a repair.

    Idempotent -- the underlying write is an upsert -- so it is safe to re-run after
    ``ds migrate activate`` releases a newer artifact migration. Files are left in place;
    the authority takes precedence on read, so a stale disk copy is shadowed rather than
    consulted.
    """
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.artifacts import KIND_TO_FILENAME, backfill_wo_artifacts

    root = Path(planning_root).resolve() if planning_root else (source_root / ".planning")
    if not (root / "work-orders").is_dir():
        print(f"No work-order artifacts to backfill under {root}", file=sys.stderr)
        return 1
    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path

    if dry_run:
        # COUNT WITHOUT WRITING. A backfill that reports "162 written" is worth
        # inspecting before it runs against the live authority, and the count is the
        # thing an operator actually wants to see first.
        pending = 0
        for wo_dir in sorted((root / "work-orders").iterdir()):
            if not wo_dir.is_dir():
                continue
            pending += sum(1 for fname in KIND_TO_FILENAME.values() if (wo_dir / fname).is_file())
        print(f"{pending} artifact file(s) under {root} would be written to {db_path}")
        return 0

    written, failures = backfill_wo_artifacts(root, db_path=db_path)
    print(f"Backfilled {written} artifact(s) from {root} into the authority.")
    if failures:
        # A PARTIAL RECOVERY IS REPORTED AS PARTIAL. The loop no longer aborts on the
        # first raise, so "170 recovered, 1 locked" is now possible -- and reporting only
        # the 170 would be the same silence this command exists to end.
        print(f"{len(failures)} artifact(s) did NOT land:", file=sys.stderr)
        for line in failures[:20]:
            print(f"  - {line}", file=sys.stderr)
        if len(failures) > 20:
            print(f"  ... and {len(failures) - 20} more", file=sys.stderr)
        print(
            "Re-run this command once the authority accepts writes; it is an upsert, so "
            "the artifacts that already landed are not duplicated.",
            file=sys.stderr,
        )
        return 1
    if written == 0:
        # ZERO IS AMBIGUOUS AND MUST NOT READ AS SUCCESS. Either there was nothing to
        # do, or the artifact table is absent and every write no-op'd -- the same
        # silence this whole fix is about.
        print(
            "0 written: either everything was already stored, or the artifact table is "
            "absent on this authority (run `ds migrate activate`, then re-run this).",
            file=sys.stderr,
        )
        return 1
    return 0


def _work_order_packet(
    *,
    work_order_id: str,
    target: str,
    storage_root: Path | None,
    source_root: Path | None = None,
    dream_studio_home: Path | None = None,
) -> int:
    """Render a WO execution packet on demand and print it (WO-FILESDB-C1).

    Derive-on-demand: the packet is rendered from the WO and printed to stdout —
    no ``rendered/<target>.md`` disk cache is written (that write path is retired
    in WO-FILESDB-C5). Reading the file-backed WO is a read, not a write.

    The packet is stored only once a work order is started, so "Work Order not found"
    was also the answer for one that exists in the authority and has not been. When
    ``source_root`` is given the authority is consulted before that answer is printed.
    """
    from core.work_orders.models import WorkOrderError
    from core.work_orders.renderers import render_packet_text
    from core.work_orders.storage import load_work_order
    from core.work_orders.validation import validate_work_order

    try:
        work_order, _ = load_work_order(work_order_id, storage_root=storage_root)
    except WorkOrderError as exc:
        if source_root is not None and _in_authority(work_order_id, source_root, dream_studio_home):
            print(
                f"Work order {work_order_id} exists but has not been started, so it has no"
                " stored packet. `ds work-order show` reads it whole.",
                file=sys.stderr,
            )
            return 1
        print(str(exc), file=sys.stderr)
        return 1
    result = validate_work_order(work_order)
    if not result.ok:
        print(result.format(), file=sys.stderr)
        return 1
    print(render_packet_text(result.work_order, target))
    return 0


def _in_authority(work_order_id: str, source_root: Path, dream_studio_home: Path | None) -> bool:
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.queries import work_order_project

    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    return work_order_project(work_order_id, db_path=db_path) is not None


def _work_order_show(
    *,
    work_order_id: str | None,
    source_root: Path,
    dream_studio_home: Path | None,
    graph: bool = False,
    project_id: str | None = None,
    include_closed: bool = False,
) -> int:
    """Show one work order whole, or with ``--graph`` the dependency graph of many."""
    from core.work_orders.queries import dependency_graph, get_work_order

    if graph and work_order_id:
        print("show takes either a work order id or --graph, not both.", file=sys.stderr)
        return 1
    if not graph and (project_id or include_closed):
        print("--project and --include-closed apply to --graph only.", file=sys.stderr)
        return 1
    if not graph and not work_order_id:
        print("show needs a work order id, or --graph for the dependency graph.", file=sys.stderr)
        return 1
    if graph:
        result = dependency_graph(
            project_id=project_id,
            include_closed=include_closed,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    else:
        result = get_work_order(
            work_order_id=work_order_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_list(
    *,
    project_id: str | None,
    status_filter: str | None,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    from core.work_orders.queries import list_work_orders

    result = list_work_orders(
        project_id=project_id,
        status_filter=status_filter,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_verify(
    *,
    work_order_id: str,
    source_root: Path,
    dream_studio_home: Path | None,
    protocol: str | None = None,
) -> int:
    from core.work_orders.verify import verify_work_order

    result = verify_work_order(
        work_order_id=work_order_id,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
        planning_root=source_root / ".planning",
        protocol=protocol,
    )
    if not result.get("ok"):
        print(f"Error: {result.get('error', 'unknown error')}", file=sys.stderr)
        return 1
    passed = result["passed"]
    print(f"Verification {'PASSED' if passed else 'FAILED'}: {result['summary']}")
    for tv in result.get("tasks_verified", []):
        indicator = "✓" if tv["verdict"] == "pass" else ("~" if tv["verdict"] == "partial" else "✗")
        print(f"  {indicator} [{tv['verdict']}] {tv['task_title']}: {tv['evidence']}")
    # WO-GAP-FANOUT: a gap found in an OPEN work order is now attached to it as tasks
    # rather than spawned as a sibling, so this output must say which happened. Printing
    # "Gap work orders created" for an attached gap names a work order that was never
    # created and hides where the work actually went.
    spawned = result.get("spawned_work_orders", [])
    attached = [g for g in spawned if g.get("attached_to_reviewed")]
    created = [g for g in spawned if not g.get("attached_to_reviewed")]
    if attached:
        total = sum(int(g.get("tasks_added") or 0) for g in attached)
        print(f"\nGaps added as tasks on this work order ({total}):")
        for gap in attached:
            print(f"  [{gap['type']}] {gap['title']}")
        print("  These are this work order's own remaining work — it cannot close until")
        print("  they are done. That is the tasks_done gate, not a separate backlog.")
    if created:
        print(f"\nGap work orders created ({len(created)}):")
        for wo in created:
            print(f"  [{wo['type']}] {wo['title']}  (id: {wo['work_order_id']})")

    # The bound on the attach loop is only a bound if someone can see it.
    pressure = result.get("attachment_pressure")
    if pressure:
        print(f"\nATTACHMENT PRESSURE: {pressure}")
    # WO-FILESDB-C2: verdict_path is None when the verdict was stored in the authority
    # (read it via `ds work-order artifact <id> review_verdict`).
    _vp = result.get("verdict_path")
    print(
        f"\nVerdict: {_vp if _vp else f'authority (ds work-order artifact {work_order_id} review_verdict)'}"
    )
    return 0 if passed else 1


def _work_order_attest(
    *,
    work_order_id: str,
    reason: str,
    source_root: Path,
    dream_studio_home: Path | None,
    owner_answer: str | None = None,
) -> int:
    """WO cef6ddaa residual (ii): record an operator attestation as a passing review verdict.

    For done work with no machine-traceable evidence — an auditable human certification that
    satisfies the independent_review gate. NOT force; the attestation + reason are persisted.
    """
    from core.work_orders.verify import attest_work_order

    result = attest_work_order(
        work_order_id=work_order_id,
        reason=reason,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
        planning_root=source_root / ".planning",
        owner_answer=owner_answer,
        require_owner_answer=True,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_affirm_impact(
    *,
    work_order_id: str,
    touched: list[str],
    note: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """R5 T1: record a change-impact affirmation for a work order — an explicit statement
    of which impact classes (auth/contract/migration/changelog) the change touches, per
    CLAUDE.md's Code History & Impact Guardrail. Satisfies the change_impact_affirmed
    close gate; stored in the authority as an impact_affirmation artifact."""
    from core.gates.change_impact import affirm_change_impact
    from core.installed_runtime import resolve_installed_runtime_paths

    paths = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    )
    ok = affirm_change_impact(work_order_id, touched=touched, note=note, db_path=paths.sqlite_path)
    result = {"ok": bool(ok), "work_order_id": work_order_id, "touched": touched, "note": note}
    if not ok:
        result["error"] = "impact affirmation not stored (artifact table absent?)"
    print(json.dumps(result, indent=2))
    return 0 if ok else 1


def _work_order_merge_check(
    *,
    work_order_id: str | None,
    branch: str | None,
    override: str | None,
    pull_request: int | None,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """WO-MERGE-BEFORE-VERIFY: consult the WO's own verdict before a merge.

    Exit 0 when ready (or when there is no work order to consult), 1 when the
    verdict is not green. Non-zero is a REPORT, not a block — nothing here can stop
    a merge, and `--override <reason>` records a deliberate one as a gate.bypassed
    event so the count surfaces in `ds doctor` instead of passing unremarked.

    This surface exists because the checker's own verify found it had no production
    call site: "a gate that exists, is correct, and sits where it cannot stop the
    thing it was built to stop" — the same diagnosis the work order was registered
    on, reproduced inside its own fix.
    """
    from core.gates.merge_readiness import merge_readiness, record_merge_override
    from core.installed_runtime import resolve_installed_runtime_paths

    paths = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    )
    if not work_order_id and not branch:
        # Resolve from the current branch so the common case needs no arguments.
        try:
            import subprocess

            proc = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=str(source_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if isinstance(proc.returncode, int) and proc.returncode == 0:
                branch = (proc.stdout or "").strip() or None
        except Exception:
            branch = None

    result = merge_readiness(work_order_id=work_order_id, branch=branch, db_path=paths.sqlite_path)
    if override:
        record_merge_override(
            work_order_id=result.get("work_order_id"),
            state=str(result.get("state")),
            reason=override,
            pull_request=pull_request,
        )
        result["override_recorded"] = True
        result["override_reason"] = override
    print(json.dumps(result, indent=2))
    # An override is a deliberate, recorded decision — it exits 0 so a caller that
    # chains on this command proceeds, having said why.
    return 0 if (result.get("ready") or override) else 1


def _work_order_drain_gaps(
    *,
    project_id: str,
    apply: bool,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """THE DRAIN, REACHABLE.

    ``drain_fanned_out_categories`` was written as the repeatable replacement for a
    one-off script, and the PR describing it called it repeatable -- while giving it no
    call site at all. The reachability gate this same milestone added caught it on the
    push: "a mechanism with no call site cannot do the thing it was built to do." Its
    only callers were its own tests, which is the definition the gate exists to reject.

    Preview is the default. A destructive maintenance action reports what it WOULD
    cancel and changes nothing until --apply, because the operator should be able to
    read the consolidation before it happens.
    """
    from core.event_store.studio_db import _connect
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.verify_gaps import drain_fanned_out_categories

    paths = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    )
    with _connect(paths.sqlite_path) as conn:
        result = drain_fanned_out_categories(conn, project_id, apply=apply)
        if apply:
            conn.commit()

    print(json.dumps(result, indent=2))
    verb = "Cancelled" if apply else "Would cancel"
    attached_count = result.get("attached_cancelled" if apply else "attached_would_cancel", 0)
    if not result["categories_fanned_out"] and not result.get("attached_categories_fanned_out"):
        print()
        print("No gap category has more than one open spawn or attachment. Nothing to drain.")
        return 0

    count = result.get("cancelled" if apply else "would_cancel", 0)
    print()
    print(
        f"{verb} {count} duplicate spawn(s) across {result['categories_fanned_out']} category(ies)."
    )
    for item in result["plan"]:
        print(f"  {item['category']}")
        print(f"    keep    {item['keep'][:8]}  {item['title']}")
        for wo_id in item["cancel"]:
            print(f"    cancel  {wo_id[:8]}")
    # The attached form cancels TASKS on work orders, not work orders. It was computed and
    # applied but never printed, so a run that drained only attachments said "Nothing to
    # drain." after cancelling them.
    print(
        f"{verb} {attached_count} duplicate attached task(s) across"
        f" {result.get('attached_categories_fanned_out', 0)} category(ies)."
    )
    for item in result.get("attached_plan", []):
        print(f"  {item['category']}")
        print(f"    keep    task {item['keep'][:8]}  {item['title']}")
        for task_id in item["cancel"]:
            print(f"    cancel  task {task_id[:8]}")
    if not apply:
        print()
        print("Preview only -- nothing changed. Re-run with --apply to collapse these.")
    return 0


def _work_order_next(
    *,
    project_id: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    from core.projects.queries import get_next_work_order

    result = get_next_work_order(
        project_id=project_id,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_create(
    *,
    project_id: str,
    milestone_id: str,
    title: str,
    description: str,
    work_order_type: str,
    priority: str = DEFAULT_WORK_ORDER_PRIORITY,
    originating_symptom: str | None,
    module_boundary: str | None = None,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Create a work order through the authority.

    WO-WO-LIFECYCLE-SURFACE task 1. Until this existed every authoring action was raw SQL
    by an adapter, which is both a rule violation and the reason no invariant could be
    enforced in one place.

    Surfaces two things the raw-SQL path could not. Any unverified claim in the
    description is named back -- a work order registered this week asserted that an
    unprojectable event "retries forever" when the framework already dead-lettered, and
    had to be retitled NO WORK NEEDED. And the reminder that a work order carries more
    than one task, because 49 of 128 open ones do not.
    """
    from core.work_orders.mutations import create_work_order

    result = create_work_order(
        project_id=project_id,
        milestone_id=milestone_id,
        title=title,
        description=description,
        work_order_type=work_order_type,
        priority=priority,
        originating_symptom=originating_symptom,
        module_boundary=module_boundary,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result, indent=2))
    if not result.get("ok"):
        return 1

    wo_id = result.get("work_order_id", "")
    nl = chr(10)
    if result.get("unverified_claims"):
        print(f"{nl}UNVERIFIED CLAIM: {result['unverified_claims']}")
    print(
        f"{nl}Work order created: {wo_id[:8]}"
        f"{nl}A work order carries MORE THAN ONE task. Add them with:"
        f"{nl}  ds work-order add-task {wo_id} --title ... --acceptance TEST-CHECK:..."
    )
    return 0


def _work_order_add_task(
    *,
    work_order_id: str,
    title: str,
    description: str,
    acceptance_criteria: str | None,
    project_id: str | None,
    source_root: Path,
    dream_studio_home: Path | None,
    why: str | None = None,
    scaffold_test: str | None = None,
) -> int:
    """Add a task through the authority. Tasks live in SQLite, never in a document.

    Delegates to `core.work_orders.mutations.add_task` -- the full admission-then-create
    orchestration (criterion + boundary + duplicate checks, then the row write) used to live only
    here; it is now the one door both this CLI and `ds_work_order_add_task` (MCP) reach,
    so an MCP-created task is held to the identical gate an operator's own `ds
    work-order add-task` is. This wrapper's own job shrinks to translating that door's
    generic, kwarg-spelled messages into the flag-spelled ones an operator at a
    terminal reads (`--project`, `--why`, `--acceptance`) and printing the NOTED lines
    an unattended caller has no terminal to show.
    """
    from core.work_orders.mutations import add_task

    nl = chr(10)
    if scaffold_test:
        # TEST-FIRST FILING: write the failing test the task names, then file against it.
        # Relative to the working directory because that is where admission looks for a
        # TEST-CHECK's file, so the two cannot disagree about where the stub is.
        from core.work_orders.task_scaffold import add_task_test_first

        result = add_task_test_first(
            scaffold_test=scaffold_test,
            root=Path.cwd(),
            work_order_id=work_order_id,
            title=title,
            description=description,
            acceptance_criteria=acceptance_criteria,
            why=why,
            project_id=project_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
        if result.get("ok"):
            acceptance_criteria = f"TEST-CHECK: {result['scaffold']['node_id']}"
    else:
        result = add_task(
            work_order_id=work_order_id,
            title=title,
            description=description,
            acceptance_criteria=acceptance_criteria,
            why=why,
            project_id=project_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )

    if not result.get("ok") and "refusals" in result:
        # ADMISSION DECIDED THIS MAY NOT BE FILED. Flag-spelled for the terminal
        # that reads it -- `add_task`'s own remedy is kwarg-spelled for a programmatic
        # caller. Measured: 1766 of 3278 tasks in the authority carried no criterion
        # before this became a refusal rather than a warning after the fact.
        result["remedy"] = (
            "add --acceptance with a TEST-CHECK / SQL-CHECK, --scaffold-test PATH to file"
            " test-first against a failing stub (code that does not exist yet), or --why"
            " '<20+ characters saying why this claim cannot be computed>'"
        )
        print(json.dumps(result, indent=2))
        return 1

    if not result.get("ok") and "not projected yet" in str(result.get("error", "")):
        # `add_task` tolerates an unprojected work order the same way `create_task`
        # itself does; it just cannot derive the project id, so it asks rather than
        # refusing -- which would reject exactly the just-created work order the
        # mutation goes out of its way to accept.
        result["error"] = (
            f"Work order {work_order_id} is not projected yet, so its project could"
            " not be read. Pass --project <project_id>."
        )
        print(json.dumps(result, indent=2))
        return 1

    if not result.get("ok"):
        print(json.dumps(result, indent=2))
        return 1

    # ADMITTED, AND SAID OUT LOUD -- the same trade the declared-reason branch below
    # makes visible. An unknown that reaches no surface is a lane whose only effect is
    # on a path nobody reads, and the operator filing this task is the one person who
    # can say whether the shared check actually covers both pieces of work.
    #
    # Only unknowns that OBSERVED something are printed. The boundary check's
    # unknown means "I could not look" and fires on 155 of 175 open work orders;
    # printing it on every filing would be noise, and noise is how a signal gets
    # switched off. Keyed on the flag rather than on a check name, so the surface does
    # not have to be edited when the roster is.
    for _unknown in result.pop("unknowns", []) or []:
        if _unknown.get("observed"):
            print(f"NOTED ({_unknown['check']}): {_unknown['reason']}")

    print(json.dumps(result, indent=2))
    if result.get("unverified_claims"):
        print(f"{nl}UNVERIFIED CLAIM: {result['unverified_claims']}")
    if not acceptance_criteria:
        # Reached only when a reason was DECLARED -- admission refuses the bare case above.
        # Said out loud so a declaration is visibly a trade rather than a silent pass.
        print(
            f"{nl}Filed with no executable criterion, on a declared reason. Close cannot"
            f" verify this task by computation, so it rests on someone reading it:"
            f"{nl}  {' '.join((why or '').split())}"
        )
    return 0


def _work_order_declared_reasons(
    *,
    project_id: str | None,
    include_done: bool,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """List the tasks filed with no executable criterion, on a declared reason.

    Read-only. Each is a claim someone recorded as uncomputable; `add-task --scaffold-test`
    is how test-first work retires one. Exit 1 only when the authority cannot be read.
    """
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.task_criteria_measure import declared_reason_tasks

    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    result = declared_reason_tasks(db_path, project_id=project_id, include_done=include_done)
    print(json.dumps(result, indent=2))
    return 0 if result.get("status") == "computed" else 1


def _work_order_reconcile(
    *,
    project_id: str | None,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Report open records whose work looks finished. Never closes anything.

    Exit 0 whether or not drift is found: drift is a report, not a failure, and making it
    exit non-zero would put it on the wrong side of every `&&` an operator writes.
    """
    from core.installed_runtime import resolve_installed_runtime_paths
    from core.work_orders.reconcile import find_drift

    db_path = resolve_installed_runtime_paths(
        source_root=source_root, dream_studio_home=dream_studio_home
    ).sqlite_path
    print(find_drift(db_path=db_path, project_id=project_id).render())
    return 0


def _work_order_carry_over(
    *,
    work_order_id: str,
    task_ids: list[str],
    title: str,
    reason: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Carry out-of-scope tasks to a new linked work order.

    Deliberately does not then close the original. Closing here would make carry-over a
    close path of its own, which is how a narrow escape hatch turns into the wide one --
    the operator runs the normal close afterwards and every gate still applies.
    """
    from core.work_orders.carry_over import carry_over

    result = carry_over(
        work_order_id=work_order_id,
        task_ids=task_ids,
        reason=reason,
        title=title,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result, indent=2))
    if not result.get("ok"):
        return 1
    print(
        f"{chr(10)}Carried {len(result['moved'])} task(s) to "
        f"{result['carried_to'][:8]}; {result['remaining_tasks']} remain here."
        f"{chr(10)}The original is NOT closed. Close it through the normal gates:"
        f"{chr(10)}  {result['next_command']}"
    )
    return 0


def _work_order_carry_repair(
    *,
    project_id: str | None,
    apply: bool,
    include_unrecorded: bool,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Find carried tasks that still read open on their source, and repair them on request.

    A dry run unless ``--apply``. Exit 1 when a repair was attempted and did not take.
    """
    from core.work_orders.carry_over import repair_stuck_carries

    result = repair_stuck_carries(
        source_root=source_root,
        dream_studio_home=dream_studio_home,
        project_id=project_id,
        include_destination_record=include_unrecorded,
        apply=apply,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_amend_boundary(
    *,
    work_order_id: str,
    module_boundary: str,
    reason: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Correct a work order's module boundary through the recorded path."""
    from core.work_orders.amend_boundary import amend_module_boundary

    result = amend_module_boundary(
        work_order_id=work_order_id,
        module_boundary=module_boundary,
        reason=reason,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _work_order_repoint_ac(
    *,
    task_id: str,
    acceptance_criteria: str | None,
    reason: str,
    source_root: Path,
    dream_studio_home: Path | None,
    title: str | None = None,
    description: str | None = None,
) -> int:
    """Correct a task field through the recorded event and projection path."""
    from core.work_orders.repoint_ac import repoint_acceptance_criteria

    result = repoint_acceptance_criteria(
        task_id=task_id,
        acceptance_criteria=acceptance_criteria,
        reason=reason,
        title=title,
        description=description,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1
