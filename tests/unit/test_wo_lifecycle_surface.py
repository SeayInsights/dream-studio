"""WO-WO-LIFECYCLE-SURFACE: fan out, because a straight line is not always right.

Operator: "why can't we utilize a fan out approach across milestones or work orders that
are separate. walking down a straight line does not always make sense."

MEASURED 2026-08-26, and the straight line was IMPOSED rather than derived. The dependency
graph was already correct and already honoured — 88 edges, checked by
``NOT EXISTS (... dep_wo.status != 'closed')``. Two other things sat on top of it and
overrode it:

  1. WRITE SIDE, a hard refusal. ``start_work_order`` rejected any work order while ANY
     earlier milestone had open work. It refused to let THIS work order start:
     "Cannot start this work order — 17 work order(s) in earlier milestones are
     incomplete." The change that removes the constraint could not begin under it.

  2. READ SIDE, invisibility. ``get_next_work_order`` filtered to
     ``m.order_index = (SELECT MIN(...))`` and took ``LIMIT 1``, so only the lowest
     numbered milestone with open work was ever offered — 45 open milestones, one answer.

Neither consulted independence. Both are gone: a declared dependency blocks, milestone
order informs. Measured after the change on the live authority: the ready set returns 43
work orders across 6 milestones, 3 of them already in progress, where one was visible
before.

AND IT REPORTS WHAT IT DOES NOT KNOW. All 43 have no declared dependencies, so each says
"independence NOT verified" rather than presenting itself as safe to parallelise — the
absent-is-not-clean rule this milestone keeps relearning.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import uuid
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from core.projects.queries import ready_work_orders

_NOW = "2026-08-26T00:00:00+00:00"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "state" / "studio.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_database(path)
    return path


def _project(conn: sqlite3.Connection) -> str:
    pid = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (pid, "P", "", "active", _NOW, _NOW),
    )
    return pid


def _milestone(conn: sqlite3.Connection, pid: str, title: str, order_index: int) -> str:
    mid = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO business_milestones"
        " (milestone_id, project_id, title, description, status, order_index,"
        "  created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (mid, pid, title, "", "active", order_index, _NOW, _NOW),
    )
    return mid


def _wo(
    conn: sqlite3.Connection,
    pid: str,
    mid: str | None,
    title: str,
    *,
    status: str = "created",
    description: str = "d",
    seq: int | None = 1,
) -> str:
    wid = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, work_order_type,"
        "  status, created_at, updated_at, sequence_order)"
        " VALUES (?,?,?,?,?,'infrastructure',?,?,?,?)",
        (wid, pid, mid, title, description, status, _NOW, _NOW, seq),
    )
    return wid


def _depend(conn: sqlite3.Connection, wo: str, on: str) -> None:
    conn.execute(
        "INSERT INTO work_order_dependencies (work_order_id, depends_on_id, created_at)"
        " VALUES (?,?,?)",
        (wo, on, _NOW),
    )


# ── The ready set spans milestones ────────────────────────────────────────────


def test_the_ready_set_spans_every_open_milestone(db):
    """THE STRAIGHT LINE, GONE. Before, only the lowest-numbered milestone with open work
    was ever offered — so a work order in milestone 90 was invisible while anything in
    milestone 1 remained open, regardless of whether they had anything to do with each
    other."""
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    first = _milestone(conn, pid, "first", 1)
    later = _milestone(conn, pid, "much later", 90)
    early_wo = _wo(conn, pid, first, "early work")
    late_wo = _wo(conn, pid, later, "independent later work")
    conn.commit()

    ready = ready_work_orders(conn, pid)
    ids = {r["work_order_id"] for r in ready}

    assert early_wo in ids
    assert late_wo in ids, "an independent later milestone must be reachable"
    assert len({r["milestone_id"] for r in ready}) == 2, "the set spans milestones"
    conn.close()


def test_a_dependency_still_blocks_a_work_order(db):
    """The constraint that IS real. Removing milestone ordering must not remove
    dependency enforcement — that would trade a false constraint for no constraint."""
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    mid = _milestone(conn, pid, "m", 1)
    blocker = _wo(conn, pid, mid, "must finish first")
    blocked = _wo(conn, pid, mid, "waits for the blocker")
    _depend(conn, blocked, blocker)
    conn.commit()

    ids = {r["work_order_id"] for r in ready_work_orders(conn, pid)}
    assert blocker in ids
    assert blocked not in ids, "a declared, unclosed dependency still blocks"

    conn.execute(
        "UPDATE business_work_orders SET status='closed' WHERE work_order_id=?", (blocker,)
    )
    conn.commit()
    ids = {r["work_order_id"] for r in ready_work_orders(conn, pid)}
    assert blocked in ids, "and releases once the dependency closes"
    conn.close()


def test_in_progress_work_orders_appear_marked(db):
    """Switching work orders is the point, so the ones already underway have to be
    visible as such — 8 were in_progress on the live authority while the surface showed
    one."""
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    mid = _milestone(conn, pid, "m", 1)
    working = _wo(conn, pid, mid, "already underway", status="in_progress")
    waiting = _wo(conn, pid, mid, "not started")
    conn.commit()

    ready = {r["work_order_id"]: r for r in ready_work_orders(conn, pid)}
    assert ready[working]["status"] == "in_progress"
    assert ready[waiting]["status"] == "created"
    conn.close()


def test_an_in_progress_work_order_appears_even_when_its_dependency_is_open(db):
    """Work already underway is a fact, not a recommendation. Hiding it because a
    dependency is open would make an in-flight work order vanish from the surface an
    operator uses to find it."""
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    mid = _milestone(conn, pid, "m", 1)
    blocker = _wo(conn, pid, mid, "open blocker")
    underway = _wo(conn, pid, mid, "started anyway", status="in_progress")
    _depend(conn, underway, blocker)
    conn.commit()

    ids = {r["work_order_id"] for r in ready_work_orders(conn, pid)}
    assert underway in ids
    conn.close()


def test_a_milestoneless_work_order_is_not_dropped(db):
    """Two open work orders have no milestone on the live authority. A LEFT JOIN keeps
    them; an INNER JOIN would silently lose work."""
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    orphan = _wo(conn, pid, None, "no milestone")
    conn.commit()
    assert orphan in {r["work_order_id"] for r in ready_work_orders(conn, pid)}
    conn.close()


# ── What the set does NOT know ────────────────────────────────────────────────


def test_no_declared_dependencies_is_reported_not_implied_safe(db):
    """88 edges across 481 sequenced work orders means most declare none. A work order
    with no recorded dependency looks independent to the selector whether or not it is,
    so the set must SAY that rather than presenting it as verified parallel-safe."""
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    mid = _milestone(conn, pid, "m", 1)
    bare = _wo(conn, pid, mid, "declares nothing")
    conn.commit()

    entry = next(r for r in ready_work_orders(conn, pid) if r["work_order_id"] == bare)
    assert entry["declared_dependencies"] == 0
    assert "NOT verified" in entry["independence"], entry["independence"]
    conn.close()


def test_a_closed_dependency_is_reported_as_actually_checked(db):
    """The converse: where a dependency WAS declared and is closed, the set may say so —
    that one really was verified."""
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    mid = _milestone(conn, pid, "m", 1)
    done = _wo(conn, pid, mid, "finished", status="created")
    dependent = _wo(conn, pid, mid, "depends on it")
    _depend(conn, dependent, done)
    conn.execute("UPDATE business_work_orders SET status='closed' WHERE work_order_id=?", (done,))
    conn.commit()

    entry = next(r for r in ready_work_orders(conn, pid) if r["work_order_id"] == dependent)
    assert entry["declared_dependencies"] == 1
    assert "all closed" in entry["independence"]
    assert "NOT verified" not in entry["independence"]
    conn.close()


def test_overlapping_module_boundaries_are_flagged_in_the_ready_set(db):
    """Independent in the dependency graph can still mean the same files, and fan-out
    makes that likely rather than theoretical.

    THERE IS NO module_boundary COLUMN — I assumed one and the query raised
    `no such column: wo.module_boundary`. The boundary is declared in the description as
    "Module boundary: a, b." and parsed by runtime.lib.enforcement.boundary_globs, the
    same parser the on-edit hook and verify use. Reusing it is why those consumers cannot
    disagree about what a work order owns.
    """
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    mid = _milestone(conn, pid, "m", 1)
    a = _wo(conn, pid, mid, "touches gaps", description="Module boundary: core/work_orders/x.py.")
    b = _wo(
        conn, pid, mid, "also touches gaps", description="Module boundary: core/work_orders/x.py."
    )
    c = _wo(conn, pid, mid, "elsewhere", description="Module boundary: interfaces/cli/y.py.")
    conn.commit()

    ready = {r["work_order_id"]: r for r in ready_work_orders(conn, pid)}
    assert ready[a].get("boundary_overlap"), "the collision must be surfaced"
    assert b[:8] in ready[a]["boundary_overlap"]
    assert "core/work_orders/x.py" in ready[a]["boundary_overlap"]
    assert not ready[c].get("boundary_overlap"), "a disjoint boundary is not a collision"
    conn.close()


def test_ready_work_orders_does_not_swallow_an_import_error(db, monkeypatch):
    """DEF-2. A parser that cannot be imported is a broken install, not an empty advisory.

    The boundary parser import used to sit inside `except Exception: return ready`, so a broken
    install answered with a ready set that had no module boundaries, no overlap warnings and
    no checkout verdicts, and nothing said why. Forcing the import to fail must reach the
    caller.
    """
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    mid = _milestone(conn, pid, "m", 1)
    _wo(conn, pid, mid, "any work", description="Module boundary: core/work_orders/x.py.")
    conn.commit()

    monkeypatch.setitem(sys.modules, "core.work_orders.boundary", None)
    with pytest.raises(ImportError):
        ready_work_orders(conn, pid)
    conn.close()


def test_ready_work_orders_answer_is_unchanged_for_a_healthy_install(db):
    """With the parser importable the set carries the boundary, the overlap warning and a
    checkout verdict on every entry, exactly as before the import was unguarded."""
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    mid = _milestone(conn, pid, "m", 1)
    a = _wo(conn, pid, mid, "one", description="Module boundary: core/work_orders/x.py.")
    b = _wo(conn, pid, mid, "two", description="Module boundary: core/work_orders/x.py.")
    conn.commit()

    ready = {r["work_order_id"]: r for r in ready_work_orders(conn, pid)}
    assert set(ready) == {a, b}
    for entry in ready.values():
        assert entry["module_boundary"] == ["core/work_orders/x.py"]
        assert "checkout" in entry
        assert "_description" not in entry
    assert b[:8] in ready[a]["boundary_overlap"]
    conn.close()


def test_a_work_order_declaring_no_boundary_is_not_reported_as_colliding(db):
    """No declared boundary means nothing to compare — which is not the same as verified
    no-collision, and must not read as either a clash or an all-clear."""
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    mid = _milestone(conn, pid, "m", 1)
    bare = _wo(conn, pid, mid, "declares no boundary", description="no boundary clause here")
    conn.commit()

    entry = next(r for r in ready_work_orders(conn, pid) if r["work_order_id"] == bare)
    assert entry["module_boundary"] == []
    assert "boundary_overlap" not in entry
    conn.close()


def test_the_internal_description_does_not_leak_into_the_payload(db):
    """The description is read to parse the boundary; it is not part of the surface. A
    full description per entry would bloat every project-state response."""
    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    mid = _milestone(conn, pid, "m", 1)
    _wo(conn, pid, mid, "w", description="Module boundary: core/x.py. " + "long prose " * 50)
    conn.commit()

    for entry in ready_work_orders(conn, pid):
        assert "_description" not in entry
        assert "description" not in entry
    conn.close()


# -- WO-LOOP-TEXT-STALE: prose about an engine is a second implementation of it -


def _next_iteration_command() -> str:
    """The autonomous loop's selector instructions, as an agent reads them."""
    import yaml
    from core.config.catalog import content_root

    catalog = content_root(Path(__file__).resolve().parents[2])
    template = catalog / "canonical/workflows/execute-work-orders.yaml" if catalog else None
    if template is None or not template.is_file():
        pytest.skip("execute-work-orders template is in the optional catalog")
    data = yaml.safe_load(template.read_text(encoding="utf-8"))
    node = next(n for n in data["nodes"] if n["id"] == "next-iteration")
    return node["command"]


def _live_bullets(command: str) -> list[str]:
    """Bullets are live claims. The correction note quotes the old text as history, so a
    substring search over the whole block cannot tell an assertion from a citation -- the
    same quotation problem the evidence-backed-output gate had to solve."""
    return [ln.strip() for ln in command.splitlines() if ln.strip().startswith("- ")]


def test_the_loop_text_matches_the_selector():
    """MEASURED 2026-08-28. The node told an agent the selector was "scoped to the
    milestone with the lowest order_index that has open WOs" and that "WOs without a valid
    milestone are excluded (never surfaced)", then added "Trust the selector output
    exactly".

    PR #681 removed the `m.order_index = (SELECT MIN(...))` filter and changed the
    milestone join to a LEFT JOIN, making both false. An agent following the old text
    faithfully would have worked AGAINST the fan-out -- and the stale copy is the one an
    agent reads.
    """
    command = _next_iteration_command()
    bullets = " ".join(_live_bullets(command))

    assert "lowest order_index" not in bullets, (
        "a live bullet still claims milestone-scoped selection, which the engine no " "longer does"
    )
    assert "never surfaced" not in bullets, (
        "a live bullet still claims milestone-less work orders are excluded; the join is "
        "a LEFT JOIN and two such work orders exist on the live authority"
    )
    assert "EVERY open milestone" in command
    assert "LEFT JOIN" in command


def test_the_engine_still_matches_what_the_text_now_claims():
    """THE OTHER DIRECTION, which is what makes this a pin rather than a one-off edit.
    If someone reinstates milestone scoping in the query, this fails and points at the
    prose that would then be lying."""
    source = Path("core/projects/queries.py").read_text(encoding="utf-8")

    body = source.split("def get_next_work_order", 1)[1].split("def ", 1)[0]
    assert "order_index = (SELECT MIN" not in body, (
        "get_next_work_order scopes to one milestone again -- the loop text now says every "
        "open milestone is reachable, so one of the two is wrong"
    )
    assert "LEFT JOIN business_milestones" in body, (
        "the milestone join is no longer a LEFT JOIN -- milestone-less work orders would "
        "be dropped, which the loop text says does not happen"
    )


def test_the_correction_records_what_changed_and_why():
    """A silent edit leaves the next reader unable to tell which of two contradictory
    descriptions was ever true. The note names the PR and states the old text was false."""
    command = _next_iteration_command()
    assert "previously said" in command
    assert "#681" in command
    assert "making both statements false" in command


def _one(db: Path, sql: str, params: tuple) -> str | None:
    """First column of the first row, or None."""
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(sql, params).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


# -- Task 1: the authoring door --------------------------------------------------


def _run(argv: list[str], home: Path) -> tuple[int, str]:
    """Drive the REAL parser and dispatcher, not the handler functions.

    Calling the handlers directly would prove they work while leaving the thing the task
    is about -- that a person can type this -- unproven. A wrong `dest=`, a parser never
    registered, or a dispatch branch that was never added would all pass a handler-level
    test and fail a user.

    THE ENV OVERRIDES ARE LOAD-BEARING. ``create_*`` accepts ``dream_studio_home`` but its
    event path ignores it: ``write_event`` resolves ``get_spool_root()`` and ``sync_tick()``
    builds a ``ProjectionRunner()`` with no path, so both follow process-wide environment
    rather than the argument. conftest's autouse ``guard_real_homedir`` already keeps that
    off the operator's authority -- measured, the live orphan count did not move across
    these runs -- but its guard DB is a different temp file from the ``db`` fixture, so
    without this the row materialises somewhere the test never looks. The underlying defect
    is registered as ff7c6ccc, "A temp-database mutation must not emit to the live spool".
    """
    import argparse
    import io
    import os
    from contextlib import redirect_stdout

    from interfaces.cli.commands import milestone as milestone_cmd
    from interfaces.cli.commands import work_order_dispatch as wo_cmd

    parser = argparse.ArgumentParser(prog="ds")
    sub = parser.add_subparsers(dest="command", required=True)
    milestone_cmd.register(sub)
    wo_cmd.register(sub)

    args = parser.parse_args(argv)
    module = milestone_cmd if args.command == "milestone" else wo_cmd

    keys = ("DREAM_STUDIO_HOME", "DS_SPOOL_ROOT", "DREAM_STUDIO_DB_PATH")
    prior = {k: os.environ.get(k) for k in keys}
    os.environ["DREAM_STUDIO_HOME"] = str(home)
    os.environ["DS_SPOOL_ROOT"] = str(home / "events")
    os.environ["DREAM_STUDIO_DB_PATH"] = str(home / "state" / "studio.db")
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            code = module.dispatch(args, source_root=home, dream_studio_home=home)
    finally:
        for key, value in prior.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return code, buf.getvalue()


def test_a_milestone_work_order_and_task_can_be_created_from_the_cli(db, tmp_path):
    """THE REASON THIS TASK EXISTS.

    ``create_milestone``, ``create_work_order`` and ``create_task`` all existed and all
    emitted canonical events. What did not exist was any way to reach them from the CLI:
    ``ds milestone`` offered only close/list/status, and ``ds work-order`` offered
    start/close/task-done but no create and no add-task.

    So every authoring action was raw SQL by an adapter. That is a rule violation on its
    own -- ``rule3-cli-business-state-writer`` says the CLI owns business-state writes --
    and it is also why no structural invariant could be enforced: with no single door,
    there was nowhere to put a check. Measured on the live authority 2026-08-28: 49 of 128
    open work orders carry one task or none, and 29 of 45 open milestones carry one open
    work order or none. Nothing could have refused those.
    """
    import sqlite3
    import uuid

    pid = str(uuid.uuid4())
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (pid, "P", "", "active", _NOW, _NOW),
    )
    conn.commit()
    conn.close()

    code, out = _run(
        [
            "milestone",
            "create",
            pid,
            "--title",
            "Ship the authoring door",
            "--description",
            "A fixture milestone for this test: it gives the work orders below it something real to belong to, and it carries a prompt because one is now required.",
            "--order",
            "1",
        ],
        tmp_path,
    )
    assert code == 0, out
    mid = _one(db, "SELECT milestone_id FROM business_milestones WHERE project_id = ?", (pid,))
    assert mid, "the milestone event did not reach the projection"

    code, out = _run(
        [
            "work-order",
            "create",
            pid,
            "--milestone",
            mid,
            "--title",
            "Wire the CLI",
            "--description",
            "A fixture work order for this test: it exists so the lifecycle under test has a real unit of work to act on, and it carries a prompt because one is now required.",
            "--type",
            "infrastructure",
            "--module-boundary",
            "interfaces/cli/commands",
        ],
        tmp_path,
    )
    assert code == 0, out
    wid = _one(db, "SELECT work_order_id FROM business_work_orders WHERE milestone_id = ?", (mid,))
    assert wid, "the work order event did not reach the projection"

    code, out = _run(
        [
            "work-order",
            "add-task",
            wid,
            "--title",
            "Add the parser",
            "--acceptance",
            "TEST-CHECK: tests/unit/test_wo_lifecycle_surface.py",
        ],
        tmp_path,
    )
    assert code == 0, out
    tid = _one(db, "SELECT task_id FROM business_tasks WHERE work_order_id = ?", (wid,))
    assert tid, "the task event did not reach the projection"


def test_creating_a_work_order_says_it_needs_more_than_one_task(db, tmp_path):
    """A door is only worth having if it says what good work looks like on the way through.

    49 of 128 open work orders carry one task or none -- not because anyone decided a
    single-task work order was right, but because nothing ever said otherwise at the moment
    of creation. Task 2 turns this into a refusal; the message has to be there first, or
    the refusal arrives with no prior warning.
    """
    import sqlite3
    import uuid

    pid, mid = str(uuid.uuid4()), str(uuid.uuid4())
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (pid, "P", "", "active", _NOW, _NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones"
        " (milestone_id, project_id, title, description, status, order_index,"
        "  created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (mid, pid, "M", "", "active", 1, _NOW, _NOW),
    )
    conn.commit()
    conn.close()

    code, out = _run(
        [
            "work-order",
            "create",
            pid,
            "--milestone",
            mid,
            "--title",
            "T",
            "--description",
            "A fixture work order for this test: it exists so the lifecycle under test has a real unit of work to act on, and it carries a prompt because one is now required.",
            "--module-boundary",
            "core/work_orders",
        ],
        tmp_path,
    )
    assert code == 0, out
    assert "MORE THAN ONE task" in out
    assert "add-task" in out, "and it must name the command that fixes it"


def test_a_task_with_no_executable_criterion_is_told_so(db, tmp_path):
    """Close re-runs a task's acceptance criterion. A task without one cannot be verified
    at close -- it can only be asserted done. Saying so at creation is the cheapest moment;
    by close the author has moved on."""
    import sqlite3
    import uuid

    pid, mid = str(uuid.uuid4()), str(uuid.uuid4())
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (pid, "P", "", "active", _NOW, _NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones"
        " (milestone_id, project_id, title, description, status, order_index,"
        "  created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (mid, pid, "M", "", "active", 1, _NOW, _NOW),
    )
    conn.commit()
    conn.close()

    _run(
        [
            "work-order",
            "create",
            pid,
            "--milestone",
            mid,
            "--title",
            "T",
            "--description",
            "A fixture work order for this test: it exists so the lifecycle under test has a real unit of work to act on, and it carries a prompt because one is now required.",
            "--module-boundary",
            "core/work_orders",
        ],
        tmp_path,
    )
    wid = _one(db, "SELECT work_order_id FROM business_work_orders WHERE milestone_id = ?", (mid,))

    # A WARNING BECAME A REFUSAL (rule 15, ds-workorder router). This test's own docstring
    # says saying so at creation is the cheapest moment; refusing at creation serves that
    # more strongly than printing after the row was already written. Measured cause: 1766
    # of 3278 tasks carried no criterion under the warning.
    code, bare = _run(["work-order", "add-task", wid, "--title", "T"], tmp_path)
    assert code == 1, "a refusal that exits 0 is a suggestion"
    assert "refused to file this task" in bare
    assert "a-criterion-nobody-can-run" in bare, "the refusal must name the check that raised it"
    assert "TEST-CHECK" in bare, "the message must name what would satisfy it"
    assert "--why" in bare, "and the escape it will accept"

    code, withac = _run(
        [
            "work-order",
            "add-task",
            wid,
            "--title",
            "T",
            "--acceptance",
            "TEST-CHECK: tests/unit/test_wo_lifecycle_surface.py::y",
        ],
        tmp_path,
    )
    assert code == 0, withac
    assert (
        "refused to file this task" not in withac
    ), "it refused a task that HAS a criterion -- that would be a wall, not a review"

    # And the declared escape files the task, saying out loud what it rests on.
    code, declared = _run(
        [
            "work-order",
            "add-task",
            wid,
            "--title",
            "Operator attests the thing",
            "--why",
            "No computation can establish that a person accepted a risk; only they can.",
        ],
        tmp_path,
    )
    assert code == 0, declared
    assert "on a declared reason" in declared


def test_add_task_asks_for_the_project_rather_than_refusing_an_unprojected_work_order(db, tmp_path):
    """``create_task`` deliberately tolerates a work order that was emitted but not yet
    materialised -- the comment in ``mutations.py`` says so. It needs a project id it does
    not derive, so the CLI reads one from the work order row. When the row is absent the
    CLI must ASK, not refuse: refusing would reject exactly the just-created work order the
    mutation goes out of its way to accept.
    """
    import uuid

    # CARRIES A CRITERION ON PURPOSE. Admission runs BEFORE the project lookup -- whether a
    # criterion is executable is a property of the text and needs no database -- so a
    # criterion-less fixture is refused by the criterion check and never reaches the path this test
    # is about. The cost of that ordering, recorded rather than hidden: an author with an
    # unprojected work order AND no criterion gets the criterion refusal first and this
    # guidance only on the next attempt.
    code, out = _run(
        [
            "work-order",
            "add-task",
            str(uuid.uuid4()),
            "--title",
            "T",
            "--acceptance",
            "TEST-CHECK: tests/unit/test_wo_lifecycle_surface.py::test_placeholder",
        ],
        tmp_path,
    )
    assert code == 1
    assert "--project" in out, "the error must name the way through, not just the problem"
    assert "not projected yet" in out


# -- Task 2: the two structural invariants ---------------------------------------


def _scaffold(db: Path, *, tasks: int, siblings: int) -> tuple[str, str, str]:
    """A project, a milestone with *siblings* work orders, the first carrying *tasks*."""
    import sqlite3
    import uuid

    pid, mid = str(uuid.uuid4()), str(uuid.uuid4())
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (pid, "P", "", "active", _NOW, _NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones"
        " (milestone_id, project_id, title, description, status, order_index,"
        "  created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (mid, pid, "M", "", "active", 1, _NOW, _NOW),
    )
    first = ""
    for index in range(siblings):
        wid = str(uuid.uuid4())
        first = first or wid
        conn.execute(
            "INSERT INTO business_work_orders"
            " (work_order_id, project_id, milestone_id, title, description, status,"
            "  work_order_type, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (wid, pid, mid, f"W{index}", "", "created", "infrastructure", _NOW, _NOW),
        )
        # The structural invariants judge only work orders the AUTHORITY created, and
        # `create_work_order` is what emits this event. Without it these rows are raw-SQL
        # inserts -- exactly the hermetic-fixture shape the gate is now scoped to ignore --
        # so the fixture has to look like what it is testing.
        conn.execute(
            "INSERT INTO business_canonical_events"
            " (event_id, received_at, event_type, event_timestamp, schema_version,"
            "  trace, payload, project_id, milestone_id, work_order_id, severity, source)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(uuid.uuid4()),
                _NOW,
                "work_order.created",
                _NOW,
                1,
                json.dumps({"work_order_id": wid, "project_id": pid}),
                json.dumps({"title": f"W{index}", "status": "created"}),
                pid,
                mid,
                wid,
                "info",
                "test-fixture",
            ),
        )
    for index in range(tasks):
        conn.execute(
            "INSERT INTO business_tasks"
            " (task_id, work_order_id, project_id, title, description, status,"
            "  created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), first, pid, f"T{index}", "", "pending", _NOW, _NOW),
        )
    conn.commit()
    conn.close()
    return pid, mid, first


def test_a_single_task_work_order_is_refused(db):
    """OPERATOR RULING: a work order should ALWAYS have multiple tasks.

    Measured on the live authority 2026-08-28: 49 of 128 open work orders carry one task
    or none. A single-task work order is a task wearing the wrong label -- it closes on
    one check and gets almost none of the verification a work order is supposed to attract.

    Judged at START, not at creation. A work order has zero tasks at the moment it is
    created, always, including every correct one; a creation-time check could only refuse
    everything or nothing. Start is where the authority treats the structure as final -- it
    writes the context and hands the task list to whoever executes it -- and it is the last
    point where adding a task is cheap.
    """
    from core.work_orders.structural_invariants import check_structure

    _, _, wid = _scaffold(db, tasks=1, siblings=2)
    violations = check_structure(wid, db_path=db)

    assert [v.scope for v in violations] == [
        "work_order"
    ], f"expected only the task invariant to fire, got {[v.scope for v in violations]}"
    assert violations[0].found == 1
    assert "add-task" in violations[0].message, "a refusal must name the command that fixes it"

    _, _, ok_wid = _scaffold(db, tasks=2, siblings=2)
    assert check_structure(ok_wid, db_path=db) == [], "two tasks satisfies the invariant"


def test_a_single_work_order_milestone_is_refused(db):
    """OPERATOR RULING: a milestone should ALWAYS have more than one work order.

    Measured 2026-08-28: 29 of 45 open milestones carry one open work order or none. A
    one-work-order milestone is a work order with extra ceremony -- it sequences nothing,
    and its close gates grade a single diff twice.
    """
    from core.work_orders.structural_invariants import check_structure

    _, _, wid = _scaffold(db, tasks=3, siblings=1)
    violations = check_structure(wid, db_path=db)

    assert [v.scope for v in violations] == ["milestone"]
    assert violations[0].found == 1
    assert "ds work-order create" in violations[0].message


def test_both_invariants_are_reported_together(db):
    """Reporting one at a time would make the author fix, retry, and be refused again.
    Every violation the check can see is returned in one pass."""
    from core.work_orders.structural_invariants import check_structure

    _, _, wid = _scaffold(db, tasks=0, siblings=1)
    assert {v.scope for v in check_structure(wid, db_path=db)} == {"work_order", "milestone"}


def test_closed_siblings_still_count_toward_the_milestone(db):
    """Counting only OPEN siblings would call a finished milestone malformed: its work
    orders are closed precisely because it went well."""
    import sqlite3

    from core.work_orders.structural_invariants import check_structure

    _, mid, wid = _scaffold(db, tasks=2, siblings=2)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE business_work_orders SET status = 'closed'"
        " WHERE milestone_id = ? AND work_order_id != ?",
        (mid, wid),
    )
    conn.commit()
    conn.close()

    assert check_structure(wid, db_path=db) == []


def test_a_work_order_with_no_milestone_is_not_judged_on_the_milestone_invariant(db):
    """There is nothing to count. Inventing a verdict from missing data is the failure
    this repository keeps finding elsewhere -- absent is not the same as violating."""
    import sqlite3

    from core.work_orders.structural_invariants import check_structure

    _, _, wid = _scaffold(db, tasks=2, siblings=1)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE business_work_orders SET milestone_id = NULL WHERE work_order_id = ?", (wid,)
    )
    conn.commit()
    conn.close()

    assert check_structure(wid, db_path=db) == []


def test_an_unprojected_work_order_is_not_judged(db):
    """A work order created seconds ago may not be materialised yet. Refusing it would
    reject exactly the case the create path goes out of its way to support."""
    import uuid

    from core.work_orders.structural_invariants import check_structure

    assert check_structure(str(uuid.uuid4()), db_path=db) == []


def test_the_escape_is_a_recorded_reason_not_a_flag(db):
    """NEVER SILENTLY ALLOW. ``--force`` would be silent allowance under another name: it
    leaves no trace a later reader can weigh. The exception is stored on the work order as
    an operator_decision, so an exception is a thing that exists rather than an absence."""
    import pytest as _pytest

    from core.work_orders.structural_invariants import record_exception, recorded_exception

    _, _, wid = _scaffold(db, tasks=1, siblings=2)
    assert recorded_exception(wid, db_path=db) is None

    with _pytest.raises(ValueError) as exc:
        record_exception(wid, "n/a", db_path=db)
    assert "weigh" in str(exc.value), "an empty reason must be refused, not stored"

    record_exception(wid, "One task because the whole change is one line in one file.", db_path=db)
    assert "one line in one file" in (recorded_exception(wid, db_path=db) or "")


def test_an_exception_that_could_not_be_recorded_is_not_reported_as_recorded(db):
    """A RECORDED REASON THAT WAS NOT RECORDED IS WORSE THAN NO ESCAPE AT ALL.

    ``record_exception`` used to return False when the artifact write no-op'd, and both
    callers (``start_work_order`` and the close CLI) catch only ValueError -- so
    ``--accept-structure`` printed success, stored nothing, and the next close refused
    with the identical message. The operator's reasonable conclusion is that the flag
    does not work.

    Simulated with an authority whose artifact table is absent, which is the real
    condition that produced the False (migration unreleased).
    """
    import pytest as _pytest

    from core.work_orders.structural_invariants import record_exception, recorded_exception

    _, _, wid = _scaffold(db, tasks=1, siblings=2)
    conn = sqlite3.connect(str(db))
    conn.execute("DROP TABLE IF EXISTS business_work_order_artifacts")
    conn.commit()
    conn.close()

    reason = "One task because the whole change is one line in one file."
    with _pytest.raises(ValueError) as exc:
        record_exception(wid, reason, db_path=db)
    assert "could not be recorded" in str(exc.value)
    # And it says what to do about it rather than leaving the operator to find --force.
    assert "refuse again" in str(exc.value)
    assert recorded_exception(wid, db_path=db) is None


def test_a_gate_that_cannot_read_its_data_does_not_report_clean(db):
    """ABSENT IS NOT CLEAN. ``check_structure`` returned [] on a database error -- no
    violations -- so a broken authority silently PASSED the gate, on exactly the work
    orders whose data is broken. It must block and say it could not evaluate."""
    from core.work_orders.structural_invariants import check_structure

    _, _, wid = _scaffold(db, tasks=1, siblings=2)
    conn = sqlite3.connect(str(db))
    conn.execute("DROP TABLE business_tasks")
    conn.commit()
    conn.close()

    violations = check_structure(wid, db_path=db)
    assert violations, "a gate that cannot count tasks has not found the WO clean"
    assert violations[0].scope == "unevaluated"
    assert "BLOCKS rather than passes" in violations[0].message


def _complete_all_tasks(db: Path, work_order_id: str) -> None:
    """Satisfy tasks_done so the structural gate is what the close is judged on.

    Without this the close fails on tasks_done and a test asserting "refused" would pass
    for the wrong reason -- the failure this repository keeps finding in its own tests.
    """
    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE business_tasks SET status = 'complete' WHERE work_order_id = ?",
        (work_order_id,),
    )
    conn.commit()
    conn.close()


def _ready_to_close(db: Path, work_order_id: str) -> None:
    """Move a freshly scaffolded work order to a phase close will actually evaluate.

    close accepts only pushed/ci_issues; these tests exercise gates OTHER than the
    phase (structural invariants, tasks_done, carry-over), so the phase itself must not
    be what refuses the close -- `_scaffold` leaves a work order at `created`.
    """
    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE business_work_orders SET status = 'pushed' WHERE work_order_id = ?",
        (work_order_id,),
    )
    conn.commit()
    conn.close()


def test_start_reports_the_invariants_without_blocking(db, tmp_path, monkeypatch):
    """START REPORTS; CLOSE REFUSES. Refusing here looked right and was wrong.

    ds-project decomposes only the first work order of the first milestone; its own
    instructions say the rest "get tasks when they are started (by calling
    start_work_order())". So a work order legitimately arrives at start with zero tasks and
    acquires them a moment later. Refusing here blocked the documented authoring path --
    measured, it broke 18 existing tests whose fixtures seed a work order and no tasks,
    which is exactly the shape start is supposed to accept.

    Silence would be wrong too: the author is about to write tasks, which is the cheapest
    possible moment to hear that one is not enough.
    """
    from core.work_orders.start_main import start_work_order

    _, _, wid = _scaffold(db, tasks=1, siblings=1)
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))

    result = start_work_order(
        work_order_id=wid,
        source_root=tmp_path,
        dream_studio_home=tmp_path,
        planning_root=tmp_path / ".planning",
    )

    assert result["ok"] is True, result.get("error")
    assert {v["scope"] for v in result["structure_violations"]} == {"work_order", "milestone"}
    assert "does not block the start" in result["structure_warning"]
    assert (
        "block the close" in result["structure_warning"]
    ), "a warning must say what it will cost later, or it reads as optional"


def test_a_well_formed_work_order_starts_without_a_warning(db, tmp_path, monkeypatch):
    """The warning must be silent when the invariants hold, or it is noise and gets
    filtered out along with everything else printed at start."""
    from core.work_orders.start_main import start_work_order

    _, _, wid = _scaffold(db, tasks=2, siblings=2)
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))

    result = start_work_order(
        work_order_id=wid,
        source_root=tmp_path,
        dream_studio_home=tmp_path,
        planning_root=tmp_path / ".planning",
    )
    assert result["ok"] is True, result.get("error")
    assert "structure_warning" not in result


def test_closing_a_malformed_work_order_is_refused_with_the_escape_named(db, tmp_path):
    """THE REFUSAL, at the moment the claim is made.

    Close is where "this work order is done" gets asserted. One task then is not a
    not-yet -- it is a finished unit that was mis-sized, and the count is a fact.

    The message must name the escape. A refusal that only states the problem sends the
    author looking for a way around it, and the way they find is --force, which bypasses
    every gate at once and records no reasoning about this one.
    """
    from core.work_orders.close import close_work_order

    _, _, wid = _scaffold(db, tasks=1, siblings=1)
    _complete_all_tasks(db, wid)
    _ready_to_close(db, wid)

    result = close_work_order(
        work_order_id=wid,
        source_root=tmp_path,
        dream_studio_home=tmp_path,
        skip_verify=True,
    )

    assert result["ok"] is False
    failures = " ".join(result.get("failures", []))
    assert "structural_invariants" in failures, result
    assert "--accept-structure" in failures, "the refusal must name the escape"
    assert "`--force` is not the answer" in failures


def test_a_recorded_reason_lets_the_close_through(db, tmp_path):
    """The escape has to actually work, or it is a wall with a sign on it -- and a wall
    gets routed around by the next person who edits the check."""
    from core.work_orders.close import close_work_order
    from core.work_orders.structural_invariants import record_exception

    _, _, wid = _scaffold(db, tasks=1, siblings=1)
    _complete_all_tasks(db, wid)
    _ready_to_close(db, wid)
    record_exception(wid, "Single task: the change is one constant in one file.", db_path=db)

    result = close_work_order(
        work_order_id=wid,
        source_root=tmp_path,
        dream_studio_home=tmp_path,
        skip_verify=True,
    )
    failures = " ".join(result.get("failures", []))
    assert "structural_invariants" not in failures, failures


def test_a_well_formed_work_order_is_not_refused_at_close(db, tmp_path):
    """The gate has to be satisfiable by doing the right thing, not only by the escape."""
    from core.work_orders.close import close_work_order

    _, _, wid = _scaffold(db, tasks=2, siblings=2)
    _complete_all_tasks(db, wid)
    _ready_to_close(db, wid)

    result = close_work_order(
        work_order_id=wid,
        source_root=tmp_path,
        dream_studio_home=tmp_path,
        skip_verify=True,
    )
    failures = " ".join(result.get("failures", []))
    assert "structural_invariants" not in failures, failures


def test_the_preview_and_the_close_agree_about_the_invariants(db, tmp_path):
    """A preview that omits a blocking gate is worse than no preview: it tells an author
    they are ready to close, and then the close refuses. `check_close_gates` builds its own
    failure list rather than sharing one with `close_work_order`, so every gate has to be
    added in two places -- the enumerate-the-call-sites failure this session already made
    twice, once with a completion prompt formatter and once with a milestone join.
    """
    from core.work_orders.close import check_close_gates, close_work_order

    _, _, wid = _scaffold(db, tasks=1, siblings=1)
    _complete_all_tasks(db, wid)
    _ready_to_close(db, wid)

    preview = check_close_gates(work_order_id=wid, source_root=tmp_path, dream_studio_home=tmp_path)
    closed = close_work_order(
        work_order_id=wid, source_root=tmp_path, dream_studio_home=tmp_path, skip_verify=True
    )

    assert any("structural_invariants" in f for f in preview["gate_failures"]), preview
    assert any("structural_invariants" in f for f in closed.get("failures", [])), closed
    assert preview["gates_pass"] is False


def test_the_refusal_names_the_command_it_can_actually_be_answered_with(db, tmp_path):
    """The refusal happens at CLOSE, so it must name close. The first cut said
    `ds work-order start <id> --accept-structure` -- telling someone trying to close a work
    order to re-start it. A message that names the wrong command sends the reader to the
    thing that IS reachable, which is `--force`.
    """
    from core.work_orders.close import close_work_order

    _, _, wid = _scaffold(db, tasks=1, siblings=1)
    _complete_all_tasks(db, wid)
    _ready_to_close(db, wid)
    result = close_work_order(
        work_order_id=wid, source_root=tmp_path, dream_studio_home=tmp_path, skip_verify=True
    )

    failures = " ".join(result.get("failures", []))
    assert "ds work-order close" in failures
    assert "ds work-order start" not in failures


def test_the_close_cli_records_the_reason_before_it_closes(db, tmp_path, monkeypatch):
    """Recording the exception AFTER attempting the close would need a second close to take
    effect -- which is how an escape hatch becomes a thing people run twice without reading
    what it said the first time."""
    import argparse

    from interfaces.cli.commands import work_order_dispatch as wo_cmd

    _, _, wid = _scaffold(db, tasks=1, siblings=1)
    _complete_all_tasks(db, wid)
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))

    parser = argparse.ArgumentParser(prog="ds")
    sub = parser.add_subparsers(dest="command", required=True)
    wo_cmd.register(sub)
    args = parser.parse_args(
        [
            "work-order",
            "close",
            wid,
            "--skip-verify",
            "--accept-structure",
            "One task: the change is a single constant.",
        ]
    )
    wo_cmd.dispatch(args, source_root=tmp_path, dream_studio_home=tmp_path)

    from core.work_orders.structural_invariants import recorded_exception

    assert "single constant" in (recorded_exception(wid, db_path=db) or "")


# -- Task 6: an edit belongs to the work order whose boundary contains it --------


def _enforcement(db: Path, monkeypatch):
    """The enforcement lib pointed at a temp authority.

    ``AUTHORITY_DB`` is a module constant precisely so tests can patch it -- the module
    docstring says so -- and every read goes through it.
    """
    import importlib

    enforcement = importlib.import_module("runtime.lib.enforcement")
    monkeypatch.setattr(enforcement, "AUTHORITY_DB", db)
    return enforcement


def _wo_with_boundary(db: Path, project_id: str, title: str, boundary: str, started_at: str) -> str:
    import sqlite3
    import uuid

    wid = str(uuid.uuid4())
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, status,"
        "  work_order_type, created_at, updated_at, started_at)"
        " VALUES (?,?,NULL,?,?,'in_progress','infrastructure',?,?,?)",
        (wid, project_id, title, f"Module boundary: {boundary}.", _NOW, _NOW, started_at),
    )
    conn.commit()
    conn.close()
    return wid


# -- Task 5: one write path for a generated file ---------------------------------


# -- Task 4: status that drifts makes every other count untrustworthy -------------


def test_completable_work_orders_and_milestones_are_surfaced(db):
    """WHY THIS MATTERS MORE THAN IT LOOKS. Measured on the live authority 2026-08-28: 13
    open work orders have every task complete, 25 open milestones have no open work order,
    and 4 have been in_progress since May.

    "49 of 128 open work orders carry one task or none" is only a fact if "open" means
    something. If a tenth of the open set is actually finished, every ratio quoted from it
    is quietly wrong — including the ones the structural invariants in this very work order
    were sized against. Drift does not just lose track of work; it corrupts the
    measurements the gates are built on.
    """
    import sqlite3

    from core.work_orders.reconcile import find_drift

    pid, mid, wid = _scaffold(db, tasks=2, siblings=2)
    _complete_all_tasks(db, wid)

    # A second milestone whose only work order is already closed.
    conn = sqlite3.connect(str(db))
    empty_ms = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO business_milestones"
        " (milestone_id, project_id, title, description, status, order_index,"
        "  created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (empty_ms, pid, "finished milestone", "", "active", 2, _NOW, _NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, status,"
        "  work_order_type, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (str(uuid.uuid4()), pid, empty_ms, "done", "", "closed", "infrastructure", _NOW, _NOW),
    )
    conn.commit()
    conn.close()

    drift = find_drift(db_path=db, project_id=pid)

    assert wid in {
        r["work_order_id"] for r in drift.completable_work_orders
    }, "a work order whose every task is complete is not reported as closable"
    assert empty_ms in {r["milestone_id"] for r in drift.completable_milestones}
    assert mid not in {
        r["milestone_id"] for r in drift.completable_milestones
    }, "a milestone with open work is not drift"

    rendered = drift.render()
    assert "ds work-order close" in rendered, "reporting drift without the fix is half an answer"
    assert "ds milestone close" in rendered


def test_a_work_order_with_no_tasks_is_not_reported_as_closable(db):
    """ABSENT IS NOT CLEAN — the error this repository keeps finding. A work order with
    zero tasks is not finished, it is unstarted. Reporting it as closable would turn
    "nobody has written the tasks yet" into "ready to close", and 49 such work orders exist
    on the live authority.
    """
    from core.work_orders.reconcile import find_drift

    pid, _, wid = _scaffold(db, tasks=0, siblings=2)
    assert wid not in {
        r["work_order_id"] for r in find_drift(db_path=db, project_id=pid).completable_work_orders
    }


def test_a_long_running_work_order_is_surfaced_without_being_judged(db):
    """4 work orders have been in_progress since May. That is worth a look, and it is NOT
    evidence of anything: a long-running work order may be genuinely long. It is reported
    separately from the closable ones so the two are never conflated."""
    import sqlite3

    from core.work_orders.reconcile import find_drift

    pid, _, wid = _scaffold(db, tasks=2, siblings=2)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "UPDATE business_work_orders SET status='in_progress', started_at=? WHERE work_order_id=?",
        ("2026-05-01T00:00:00+00:00", wid),
    )
    conn.commit()
    conn.close()

    drift = find_drift(db_path=db, project_id=pid, now="2026-08-28T00:00:00+00:00")
    assert wid in {r["work_order_id"] for r in drift.stale_in_progress}
    assert wid not in {
        r["work_order_id"] for r in drift.completable_work_orders
    }, "stale and closable are different claims and must not be merged"


def test_reconcile_reports_and_never_closes(db):
    """A reconciler that closed things on the operator's behalf would bypass independent
    review, the executable-AC gate and the structural invariants — for exactly the work
    orders nobody has looked at recently. That is the opposite of what it is for."""
    import sqlite3

    from core.work_orders.reconcile import find_drift

    pid, _, wid = _scaffold(db, tasks=2, siblings=2)
    _complete_all_tasks(db, wid)

    before = _one(db, "SELECT status FROM business_work_orders WHERE work_order_id=?", (wid,))
    rendered = find_drift(db_path=db, project_id=pid).render()
    after = _one(db, "SELECT status FROM business_work_orders WHERE work_order_id=?", (wid,))

    assert before == after == "created", "reconcile mutated a record it was only meant to report"
    assert "Nothing above was changed" in rendered


def test_a_null_title_is_named_rather_than_crashing_or_blanking(db):
    """FOUND BY RUNNING IT, not by imagining inputs. Several work_order rows on the live
    authority carry a NULL title — projection orphans whose project no longer exists. The
    first version crashed on them, which would make the tool unusable exactly where the
    data is worst. Printing an empty string would be worse: it hides the one property that
    identifies them."""
    import sqlite3

    from core.work_orders.reconcile import find_drift

    pid, _, wid = _scaffold(db, tasks=2, siblings=2)
    _complete_all_tasks(db, wid)
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE business_work_orders SET title=NULL WHERE work_order_id=?", (wid,))
    conn.commit()
    conn.close()

    rendered = find_drift(db_path=db, project_id=pid).render()
    assert "projection orphan" in rendered
    assert wid[:8] in rendered


# -- Task 3: honest partial close ------------------------------------------------


def _tasks_of(db: Path, work_order_id: str) -> list[tuple[str, str, str]]:
    import sqlite3

    conn = sqlite3.connect(str(db))
    try:
        return [
            (r[0], r[1], r[2])
            for r in conn.execute(
                "SELECT task_id, title, status FROM business_tasks"
                " WHERE work_order_id = ? ORDER BY created_at",
                (work_order_id,),
            ).fetchall()
        ]
    finally:
        conn.close()


def _gate_failures(db: Path, wid: str, tmp_path: Path) -> tuple[dict, str]:
    """Close, and return the result with its gate failures as one string.

    ASSERTED TO HAVE REACHED THE GATES. The carry-over tests below claim `tasks_done` is
    absent from a close's failures -- which is true of a close that returned before
    evaluating anything, so on its own it could not fail (gate-and-test-integrity lane,
    2026-09-23). A close that reached the gates says so with a non-empty failure list and
    no phase refusal; the other gates here fail for reasons these tests do not stage.
    """
    from core.work_orders.close import close_work_order

    _ready_to_close(db, wid)
    closed = close_work_order(
        work_order_id=wid, source_root=tmp_path, dream_studio_home=tmp_path, skip_verify=True
    )
    assert not closed.get("phase_refused"), closed
    assert closed.get("failures"), f"the close never reached the gates: {closed}"
    return closed, " ".join(closed["failures"])


def test_carry_over_closes_the_original_at_its_true_scope(db, tmp_path, monkeypatch):
    """THE THIRD OPTION THAT DID NOT EXIST.

    A work order turns out to be mis-scoped: some tasks belong to different work. The only
    ways to express that were --force (which records a bypass for something that is not a
    bypass) and cancelling the tasks (a lie -- the work still needs doing). Carry-over
    moves them to a linked work order and lets the original close at what it delivered.

    NARROW BY OPERATOR RULING: this is not for "I want to work on something else". Tasks
    that belong to a work order stay on it and you switch work orders instead.
    """
    from core.work_orders.carry_over import carry_over
    from core.work_orders.close import close_work_order

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    tasks = _tasks_of(db, wid)
    carry = [t[0] for t in tasks[1:]]

    # The control: before the carry-over, the pending tasks hold the close.
    _, before = _gate_failures(db, wid, tmp_path)
    assert "tasks_done" in before, before

    result = carry_over(
        work_order_id=wid,
        task_ids=carry,
        reason="These two turned out to belong to the projection work, not this one.",
        title="Projection remainder",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is True, result
    new_wo = result["carried_to"]
    assert result["remaining_tasks"] == 1

    # The remainder exists as real work somewhere else -- not cancelled, not lost.
    moved_titles = {t[1] for t in _tasks_of(db, new_wo)}
    assert moved_titles == {"T1", "T2"}
    assert all(
        status == "pending" for _, _, status in _tasks_of(db, new_wo)
    ), "carried work must arrive as work to do, not as already-settled"

    # The original can now close at its true scope, through the gates.
    _complete_all_tasks(db, wid)
    _, failures = _gate_failures(db, wid, tmp_path)
    assert "tasks_done" not in failures, failures


def test_a_carry_over_whose_split_was_not_recorded_does_not_report_success(
    db, tmp_path, monkeypatch
):
    """THE RECORD IS LOAD-BEARING, SO ITS FAILURE CANNOT BE SILENT.

    ``_check_tasks_done`` reads the carry-over artifact to exempt the carried tasks.
    By the time it is written the tasks are ALREADY gone -- task.deleted is emitted and
    the new work order exists -- so reporting ok:True on a failed write leaves the
    original PERMANENTLY UNCLOSABLE while telling the operator the carry succeeded. Both
    ``set_wo_artifact`` results were being discarded here, which is the same discarded
    return that sent 154 review verdicts to disk.

    The failure must name where the work went, because the tasks are not recoverable
    from the error alone.
    """
    from core.work_orders.carry_over import carry_over

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    carry = [t[0] for t in _tasks_of(db, wid)[1:]]

    conn = sqlite3.connect(str(db))
    conn.execute("DROP TABLE IF EXISTS business_work_order_artifacts")
    conn.commit()
    conn.close()

    result = carry_over(
        work_order_id=wid,
        task_ids=carry,
        reason="These two turned out to belong to the projection work, not this one.",
        title="Projection remainder",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is False, "an unrecorded split must not be reported as a carry"
    # Asserted as a PROPERTY, not a phrase: the message must say the record did not land
    # and why. Pinning exact wording made this fail when the advice was corrected to stop
    # prescribing a re-run that cannot work, which is a better message, not a regression.
    assert "carry-over record" in result["error"], result["error"]
    assert "refuse to close" in result["error"], result["error"]
    # The operator has to be able to find the tasks that already moved.
    assert result.get("carried_to"), "the error must name where the work went"
    assert result.get("moved"), "the error must list what was moved"


def test_a_failed_carry_over_does_not_prescribe_a_rerun_that_cannot_work(db, tmp_path, monkeypatch):
    """THE ADVICE HAS TO BE FOLLOWABLE, SO IT IS FOLLOWED.

    The failure message once said "Re-run this carry-over once the authority is writable; it is
    idempotent." It was not: the tasks were already deleted from the source, so a re-run answered
    "Not open tasks", or, if the projection had not ticked, created a SECOND work order and
    duplicated every task (WO b302834b task e3df6209). The tasks are now left open on the source
    until the record has landed and a retry adopts the copy already made, so a re-run is the
    right advice for a carry that recorded nothing; here it is run, once the table is back.
    """
    from core.work_orders.carry_over import carried_task_ids

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    carry = [t[0] for t in _tasks_of(db, wid)[1:]]

    conn = sqlite3.connect(str(db))
    ddl = [
        r[0]
        for r in conn.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name = 'business_work_order_artifacts'"
            " AND sql IS NOT NULL ORDER BY type DESC"
        )
    ]
    conn.execute("DROP TABLE IF EXISTS business_work_order_artifacts")
    conn.commit()
    conn.close()

    result = _carry(wid, carry, "Projection remainder", tmp_path)
    assert result["ok"] is False
    error = result["error"]
    # The retracted claim is gone, not reworded, and the state it describes is the true one.
    assert "idempotent" not in error and "DO NOT re-run" not in error, error
    assert "still reads open" in error and "adopted" in error, error
    assert result["carried_to"] in error
    assert result.get("recoverable_by_rerun") is True
    assert {t: s for t, _, s in _tasks_of(db, wid)}[carry[0]] == "pending"

    conn = sqlite3.connect(str(db))
    for statement in ddl:
        conn.execute(statement)
    conn.commit()
    conn.close()
    again = _carry(wid, carry, "Projection remainder", tmp_path)
    assert again["ok"] is True, again
    assert again["carried_to"] == result["carried_to"]
    assert carried_task_ids(wid, db_path=db) == set(carry)
    copies = (
        sqlite3.connect(str(db))
        .execute("SELECT COUNT(*) FROM business_tasks WHERE title IN ('T1', 'T2')")
        .fetchone()[0]
    )
    assert copies == 4, "the re-run copied the tasks again"


def test_a_half_recorded_carry_over_does_not_blame_a_table_that_exists(db, tmp_path, monkeypatch):
    """Which side landed changes both the diagnosis and the advice.

    The `not (stored_from and stored_to)` branch reported "the artifact table is absent"
    even when the write to the ORIGINAL had succeeded -- in which case the table
    demonstrably exists, the close gate can read the record, and the original IS closable,
    while the operator was told the carry had failed outright.
    """
    from core.work_orders import carry_over as carry_module

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    carry = [t[0] for t in _tasks_of(db, wid)[1:]]

    # First write lands, second does not: the half-recorded split.
    calls = {"n": 0}

    def _half(*args, **kwargs):
        calls["n"] += 1
        return calls["n"] == 1

    monkeypatch.setattr("core.work_orders.artifacts.set_wo_artifact", _half)

    result = carry_module.carry_over(
        work_order_id=wid,
        task_ids=carry,
        reason="These two turned out to belong to the projection work, not this one.",
        title="Projection remainder",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is False
    error = result["error"]
    assert "table is absent" not in error, error
    assert "predates the artifact table" not in error, error
    # It says the original's close is NOT blocked, which is the fact that changed.
    assert "DID land" in error, error
    assert "not blocked" in error, error


def test_carry_over_is_not_recorded_as_a_gate_bypass(db, tmp_path, monkeypatch):
    """THE WHOLE POINT OF BUILDING THIS RATHER THAN USING --force.

    --force closes past EVERY gate at once and records a gate.bypassed event. Using it for
    a scope change fills the bypass audit with entries that are not bypasses, which makes
    the audit useless for finding the ones that are.

    A carry-over is not a bypass: the tasks did not go unfinished, they went somewhere. So
    the close that follows must be an ordinary close -- no force, no bypassed_gates, and
    tasks_done still running on what remains.
    """
    from core.work_orders.carry_over import carry_over
    from core.work_orders.close import close_work_order

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    tasks = _tasks_of(db, wid)
    _, before = _gate_failures(db, wid, tmp_path)
    assert "tasks_done" in before, before

    carry_over(
        work_order_id=wid,
        task_ids=[tasks[2][0]],
        reason="Authored here by mistake; it belongs to the installer work order.",
        title="Installer remainder",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    _complete_all_tasks(db, wid)

    closed, failures = _gate_failures(db, wid, tmp_path)

    assert closed.get("forced") is not True, "a carry-over close must not be a forced close"
    assert not closed.get("bypassed_gates"), closed.get("bypassed_gates")
    assert "tasks_done" not in failures, failures


def test_a_deleted_task_with_no_recorded_split_still_blocks_the_close(db, tmp_path):
    """THE HOLE THIS DESIGN CLOSES.

    The obvious implementation excludes status='deleted' from tasks_done. That would make
    deleting a task a way to close a work order with its work undone -- the lie carry-over
    exists to replace, reachable in one more step.

    So the gate keys on the RECORDED SPLIT, not the status. A task deleted with no carry
    record blocks exactly as before.
    """
    import sqlite3

    from core.work_orders.close import close_work_order

    _, _, wid = _scaffold(db, tasks=2, siblings=2)
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE business_tasks SET status='deleted' WHERE work_order_id=?", (wid,))
    conn.commit()
    conn.close()
    _ready_to_close(db, wid)

    closed = close_work_order(
        work_order_id=wid, source_root=tmp_path, dream_studio_home=tmp_path, skip_verify=True
    )
    assert "tasks_done" in " ".join(
        closed.get("failures", [])
    ), "deleting every task closed the work order -- carry-over became a bypass"


def test_carrying_everything_away_is_refused(db, tmp_path, monkeypatch):
    """A work order that carries away all its tasks was not re-scoped, it was abandoned.
    Closing it afterwards would assert that work happened here when none did. The refusal
    names the honest alternatives so the reader does not go looking for --force."""
    from core.work_orders.carry_over import carry_over

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=2, siblings=2)

    result = carry_over(
        work_order_id=wid,
        task_ids=[t[0] for t in _tasks_of(db, wid)],
        reason="Everything here belongs to a different work order entirely.",
        title="All of it",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is False
    assert "abandonment" in result["error"]
    assert "ds work-order block" in result["error"]


def test_a_carry_over_without_a_real_reason_is_refused(db, tmp_path, monkeypatch):
    """The reason is the only thing distinguishing a re-scope from moving work you would
    rather do later, and no gate can read intent. An unweighable reason recorded in the
    authority is worse than none -- it looks like a decision was made."""
    from core.work_orders.carry_over import carry_over

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)

    result = carry_over(
        work_order_id=wid,
        task_ids=[_tasks_of(db, wid)[0][0]],
        reason="later",
        title="Later",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is False
    assert (
        "switch work orders instead" in result["error"]
    ), "the refusal must name what to do instead, or it reads as an obstacle"


def test_the_split_is_recorded_on_both_work_orders(db, tmp_path, monkeypatch):
    """A one-way link is how provenance is lost. The original needs the record because the
    close gate reads it; the new work order needs it because a reader who lands there must
    be able to get back to where the work came from."""
    from core.work_orders.artifacts import get_wo_artifact
    from core.work_orders.carry_over import CARRY_KEY, CARRY_KIND, carry_over

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)

    result = carry_over(
        work_order_id=wid,
        task_ids=[_tasks_of(db, wid)[0][0]],
        reason="Belongs to the reconcile work order, not this one.",
        title="Reconcile remainder",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is True

    for side in (wid, result["carried_to"]):
        raw = get_wo_artifact(side, CARRY_KIND, instance_key=CARRY_KEY, db_path=db)
        assert raw, f"no split recorded on {side}"
        assert "Belongs to the reconcile work order" in raw
        assert wid in raw and result["carried_to"] in raw, "the record must name both ends"


# -- WO 17f20d48: a misaddressed criterion can be corrected without --force -------


def _task_with_ac(db: Path, ac: str | None) -> tuple[str, str]:
    """A project + milestone + work order + one task carrying *ac*. Returns (wo, task)."""
    import sqlite3
    import uuid

    pid, mid, wid, tid = (str(uuid.uuid4()) for _ in range(4))
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (pid, "P", "", "active", _NOW, _NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones"
        " (milestone_id, project_id, title, description, status, order_index,"
        "  created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (mid, pid, "M", "", "active", 1, _NOW, _NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, status,"
        "  work_order_type, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (wid, pid, mid, "W", "", "in_progress", "infrastructure", _NOW, _NOW),
    )
    conn.execute(
        "INSERT INTO business_tasks"
        " (task_id, work_order_id, project_id, title, description, status,"
        "  acceptance_criteria, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (tid, wid, pid, "T", "", "complete", ac, _NOW, _NOW),
    )
    conn.commit()
    conn.close()
    return wid, tid


def test_an_acceptance_criterion_can_be_repointed(db, tmp_path, monkeypatch):
    """THE DEFECT, FOUND BY THE GATE REFUSING TO LIE.

    business_tasks.acceptance_criteria is COALESCEd at every write site, so it was
    write-once: a replayed or re-emitted task.created never overwrites it and no update
    mutation existed. WO 1db6de49 named
    `...::test_a_node_without_an_observable_condition_is_not_reported_complete` where the
    test is `..._is_not_reported_completed` — one character. The close gate correctly
    reported MISADDRESSED (pytest exit 4) instead of treating a missing node id as a pass,
    so a work order whose four tasks were done and shipped could not close.

    The only remaining escape was --force, which bypasses EVERY other gate to fix one
    string. That is the trade this removes.
    """
    from core.work_orders.repoint_ac import repoint_acceptance_criteria

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, tid = _task_with_ac(db, "SQL-CHECK: SELECT 1 WHERE 0")

    result = repoint_acceptance_criteria(
        task_id=tid,
        acceptance_criteria="SQL-CHECK: SELECT 1",
        reason="The original query had a typo in its predicate.",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is True, result

    stored = _one(db, "SELECT acceptance_criteria FROM business_tasks WHERE task_id=?", (tid,))
    assert (
        stored == "SQL-CHECK: SELECT 1"
    ), "the projection still COALESCEd the value — the criterion is still write-once"


def test_a_repointed_criterion_records_what_it_was(db, tmp_path, monkeypatch):
    """AN EDITABLE CRITERION IS A MOVED GOALPOST WAITING TO HAPPEN.

    Nothing can stop someone repointing a failing check at a trivially-passing one. What
    the design CAN do is make it visible: the prior value and a reason ride in the event
    payload, so both criteria are in the stream forever and a later reader can tell a typo
    fix from a weakened target.

    A silent correction would be strictly worse than the write-once column it replaces.
    """
    import json as _json
    import sqlite3

    from core.work_orders.repoint_ac import repoint_acceptance_criteria

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, tid = _task_with_ac(db, "SQL-CHECK: SELECT 1 WHERE 0")

    result = repoint_acceptance_criteria(
        task_id=tid,
        acceptance_criteria="SQL-CHECK: SELECT 1",
        reason="The original query had a typo in its predicate.",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["previous"] == "SQL-CHECK: SELECT 1 WHERE 0"

    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT payload FROM business_canonical_events WHERE event_type='task.ac_repointed'"
        ).fetchall()
    finally:
        conn.close()
    assert rows, "no task.ac_repointed event reached the canonical stream"
    payload = _json.loads(rows[-1][0])
    assert payload["previous"] == "SQL-CHECK: SELECT 1 WHERE 0"
    assert payload["acceptance_criteria"] == "SQL-CHECK: SELECT 1"
    assert "typo" in payload["reason"]


def test_a_corrected_task_title_updates_projection_and_preserves_prior_title(
    db, tmp_path, monkeypatch
):
    import json as _json
    import sqlite3

    from core.work_orders.repoint_ac import repoint_acceptance_criteria

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, tid = _task_with_ac(db, "SQL-CHECK: SELECT 1")
    result = repoint_acceptance_criteria(
        task_id=tid,
        acceptance_criteria="SQL-CHECK: SELECT 1",
        title="Require a separate AI review",
        description="Acceptance: a provider-run verdict on the reviewed commit blocks or clears the gate.",
        reason="The operator corrected the reviewer from a person to a separate AI process.",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"], result
    assert result["previous_title"] == "T"
    with sqlite3.connect(str(db)) as conn:
        title, description = conn.execute(
            "SELECT title, description FROM business_tasks WHERE task_id=?", (tid,)
        ).fetchone()
        rows = conn.execute(
            "SELECT payload FROM business_canonical_events WHERE event_type='task.ac_repointed'"
        ).fetchall()
    assert title == "Require a separate AI review"
    assert description.startswith("Acceptance: a provider-run verdict")
    payload = _json.loads(rows[-1][0])
    assert payload["previous_title"] == "T"
    assert payload["title"] == title
    assert payload["previous_description"] == ""
    assert payload["description"] == description


def test_a_task_without_a_criterion_can_correct_its_description(db, tmp_path, monkeypatch):
    import sqlite3

    from core.work_orders.repoint_ac import repoint_acceptance_criteria

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, tid = _task_with_ac(db, None)
    result = repoint_acceptance_criteria(
        task_id=tid,
        acceptance_criteria=None,
        description="Acceptance: this task records an observable result.",
        reason="The task needs an observable description while the executable check is pending.",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"], result
    with sqlite3.connect(str(db)) as conn:
        description, criterion = conn.execute(
            "SELECT description, acceptance_criteria FROM business_tasks WHERE task_id=?", (tid,)
        ).fetchone()
    assert description.startswith("Acceptance:")
    assert criterion is None


def test_a_criterion_cannot_be_repointed_at_nothing(db, tmp_path, monkeypatch):
    """THE GUARD THAT MAKES THIS A TYPO-FIXER RATHER THAN AN ESCAPE HATCH.

    Without it, repointing would be a way to aim a check at a node id that does not exist —
    which is precisely the MISADDRESSED state the close gate refuses to treat as a pass. The
    mechanism built to fix that must not be able to recreate it.
    """
    from core.work_orders.repoint_ac import repoint_acceptance_criteria

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, tid = _task_with_ac(db, "SQL-CHECK: SELECT 1")

    result = repoint_acceptance_criteria(
        task_id=tid,
        acceptance_criteria="TEST-CHECK: tests/unit/no_such_file.py::test_nothing",
        reason="Pointing it somewhere that does not exist.",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is False
    assert "misaddressed" in result["error"]


def test_repointing_without_a_reason_is_refused(db, tmp_path, monkeypatch):
    """The reason is the only thing that lets a later reader weigh the correction. An
    unweighable one recorded in the authority is worse than none — it looks like a
    decision was made."""
    from core.work_orders.repoint_ac import repoint_acceptance_criteria

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    _, tid = _task_with_ac(db, "SQL-CHECK: SELECT 1 WHERE 0")

    result = repoint_acceptance_criteria(
        task_id=tid,
        acceptance_criteria="SQL-CHECK: SELECT 1",
        reason="typo",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is False
    assert "moved goalpost" in result["error"]


def test_a_check_that_runs_and_fails_is_still_repointable_to(db, tmp_path, monkeypatch):
    """FAILING IS NOT MISADDRESSED. A check that runs and reports failure is correctly
    aimed — the work simply is not done yet. Refusing it would mean a criterion could only
    ever be repointed at something already passing, which would turn the mechanism into a
    way to guarantee green."""
    from core.work_orders.repoint_ac import repoint_acceptance_criteria

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, tid = _task_with_ac(db, "SQL-CHECK: SELECT 1")

    result = repoint_acceptance_criteria(
        task_id=tid,
        acceptance_criteria="SQL-CHECK: SELECT 1 WHERE 0",
        reason="Repointing at a check that runs but does not pass yet.",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is True, result


def test_a_gate_that_cannot_read_its_data_blocks_rather_than_passing(db, tmp_path):
    """FOUND BY AN INDEPENDENT REVIEW, IN THE MODULE WRITTEN TO ENFORCE THE OPPOSITE.

    check_structure returned [] on sqlite3.Error — no violations, which the close gate
    reads as clean. So a database error silently PASSED the structural gate, on exactly
    the work orders whose data is broken.

    That is absent-is-not-clean, the error this repository keeps finding, committed by the
    gate module itself. A gate that cannot read its data has not found the work order
    clean; it has found nothing.
    """
    from core.work_orders.structural_invariants import check_structure

    missing = tmp_path / "nowhere" / "studio.db"
    violations = check_structure("any-id", db_path=missing)

    assert violations, "an unreadable database reported the work order clean"
    assert violations[0].scope == "unevaluated"
    assert "could not be evaluated" in violations[0].message
    assert (
        "--accept-structure" in violations[0].message
    ), "blocking without naming the escape strands an operator on a legacy database"


def test_only_a_work_order_the_authority_created_is_judged(db):
    """OPERATOR RULING 2026-08-30, after the gate turned main red twice.

    The invariant is about how a human or agent SIZES real work. Applied to every close
    path it also caught hermetic test fixtures, which are one-task by design because they
    are exercising some other gate: 23 tests across 10 files, and repairing them meant
    adding setup unrelated to what each test was about — one such addition then broke four
    more, because a seeded acceptance criterion is not inert.

    `create_work_order` emits `work_order.created`; a raw SQL insert emits nothing. That
    event is the exact recorded line between a work order the authority authored and a row
    someone put in a table — no heuristic, no new column.

    NOT AN EVASION ROUTE: a row with no event is deleted by the next projection rebuild, so
    a raw-SQL work order does not survive to be closed. And measured the day this was
    scoped, the gate keeps almost all its reach: 101 of 132 open work orders are
    event-backed and 45 of those still break an invariant, against 49 before.
    """
    import sqlite3

    from core.work_orders.structural_invariants import check_structure

    # _scaffold emits work_order.created, so this one IS judged.
    _, _, authored = _scaffold(db, tasks=1, siblings=1)
    assert check_structure(
        authored, db_path=db
    ), "a work order the authority created was not judged"

    # The same malformed shape, inserted directly with no event.
    conn = sqlite3.connect(str(db))
    raw = str(uuid.uuid4())
    pid = _one(db, "SELECT project_id FROM business_work_orders WHERE work_order_id=?", (authored,))
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, status,"
        "  work_order_type, created_at, updated_at) VALUES (?,?,NULL,?,?,?,?,?,?)",
        (raw, pid, "raw", "", "created", "infrastructure", _NOW, _NOW),
    )
    conn.commit()
    conn.close()

    assert check_structure(raw, db_path=db) == [], (
        "a row inserted directly was judged — that is the hermetic-fixture case this "
        "scoping exists to exclude"
    )


def test_a_database_with_no_canonical_events_is_not_judged(db, tmp_path):
    """A database with no canonical event table is not a Dream Studio authority at all,
    and a gate about how the authority sizes work has nothing to say about one.

    Distinct from the unreadable-database case, which still BLOCKS: there the gate cannot
    read data it should be able to read; here there is no authority to speak for.
    """
    import sqlite3

    from core.work_orders.structural_invariants import check_structure

    _, _, wid = _scaffold(db, tasks=1, siblings=1)
    conn = sqlite3.connect(str(db))
    conn.execute("DROP TABLE business_canonical_events")
    conn.commit()
    conn.close()

    assert check_structure(wid, db_path=db) == []


def test_the_spool_guard_names_the_test_that_polluted():
    """WO efe2ce9d task 1. The guard aborts the whole session when a test writes to the
    operator's real ~/.dream-studio/events — correctly, that is its job. But it said only
    "Test modified real ~/.dream-studio/events", and a session that ends at test 2,400 of
    5,928 with no identifier leaves the reader to bisect by hand. I nearly did.

    It is an autouse per-test fixture, so its teardown already KNOWS which test polluted;
    the identifier was simply not in the message.

    Asserted against the source rather than by polluting the spool for real: a test that
    proves this by writing to the operator's events directory would be the very thing the
    guard exists to stop. Verified once out-of-band with a throwaway probe, which produced
    'FATAL: tests/unit/test_zz_guard_probe.py::test_this_one_pollutes_the_real_spool
    modified real ~/.dream-studio/events'.
    """
    conftest = Path(__file__).resolve().parents[1] / "conftest.py"
    src = conftest.read_text(encoding="utf-8")

    assert (
        "def guard_real_homedir(tmp_path, monkeypatch, request):" in src
    ), "the guard cannot name the test without the request fixture"
    for surface in ("events", "integrations"):
        marker = f"modified real ~/.dream-studio/{surface}"
        line = next((ln for ln in src.splitlines() if marker in ln), "")
        assert line, f"no guard message for {surface}"
        assert (
            "request.node.nodeid" in line
        ), f"the {surface} guard aborts the session without naming the test that did it"


def test_a_carry_whose_task_deleted_event_was_not_written_says_so(db, tmp_path, monkeypatch):
    """`_emit_task_deleted` swallowed a failed emit and carry_over returned a clean ok:True.

    The carry stays ok:True (it is complete and recorded, and a re-run would duplicate the
    tasks), but the tasks whose move the event stream never saw are named, so nobody learns
    from a projection rebuild that they reappeared open on the original.
    """
    import spool.writer as _writer
    from core.work_orders.carry_over import carry_over

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    carry = [t[0] for t in _tasks_of(db, wid)[1:]]

    def _refuse(_envelope):
        raise OSError("spool unwritable")

    monkeypatch.setattr(_writer, "write_event", _refuse)
    result = carry_over(
        work_order_id=wid,
        task_ids=carry,
        reason="These two turned out to belong to the projection work, not this one.",
        title="Projection remainder",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is True, result
    assert sorted(result["unrecorded_deletions"]) == sorted(carry)
    warning = " ".join(result["warnings"])
    assert "task.deleted could not be recorded" in warning and "Do not re-run" in warning


def test_a_carry_whose_events_were_written_carries_no_warning(db, tmp_path, monkeypatch):
    import spool.writer as _writer
    from core.work_orders.carry_over import carry_over

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    carry = [t[0] for t in _tasks_of(db, wid)[1:]]
    monkeypatch.setattr(_writer, "write_event", lambda _envelope: None)
    result = carry_over(
        work_order_id=wid,
        task_ids=carry,
        reason="These two turned out to belong to the projection work, not this one.",
        title="Projection remainder",
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is True, result
    assert "warnings" not in result and "unrecorded_deletions" not in result


# ── `ds work-order pushed`: what its help says it refuses is what it refuses ───


def _pushed_help(monkeypatch) -> str:
    """What `ds work-order pushed --help` prints, from the REAL parser, on one line."""
    import argparse

    from interfaces.cli.commands import work_order_dispatch as wo_cmd

    monkeypatch.setenv("COLUMNS", "500")  # argparse wraps at the terminal width
    top = argparse.ArgumentParser(prog="ds")
    wo_cmd.register(top.add_subparsers(dest="command"))
    wo_parser = top._subparsers._group_actions[0].choices["work-order"]
    pushed = next(
        a for a in wo_parser._actions if isinstance(a, argparse._SubParsersAction)
    ).choices["pushed"]
    return " ".join(pushed.format_help().split())


def test_documented_refusals_match_actual_refusals(db, tmp_path, monkeypatch):
    """`pushed` documented a refusal it did not make (while "the review still holds the work
    order": review lanes, removed since) and did not mention the one it does: the phase order.

    The help names the statuses it accepts and refuses. Here each is run for real, through the
    parser and dispatcher, against a work order in that status in a temporary home, and the sets
    must be equal in both directions: a documented refusal that is not made fails, and so does a
    refusal that is made and not documented. A work order that does not exist is refused too.
    """
    import re

    from core.work_orders.task_status import WORK_ORDER_TRANSITIONS
    from interfaces.cli import ds_route

    text = _pushed_help(monkeypatch)
    accepted_doc = re.search(r"Accepted from (\w+); from (\w+) it is a no-op\.", text)
    refused_doc = re.search(
        r"Refused from ([\w, ]+?),? and for a work order that does not exist\.", text
    )
    assert accepted_doc and refused_doc, f"the help no longer states its refusals: {text}"
    documented_accepted = set(accepted_doc.groups())
    documented_refused = set(re.findall(r"[a-z_]+", refused_doc.group(1))) - {"and"}
    # Nothing else in the help may promise a refusal (the stale text did, in other words).
    rest = text.replace(accepted_doc.group(0), "").replace(refused_doc.group(0), "")
    assert "refus" not in rest.lower(), rest

    conn = sqlite3.connect(str(db))
    pid = _project(conn)
    ids = {status: _wo(conn, pid, None, status, status=status) for status in WORK_ORDER_TRANSITIONS}
    conn.commit()
    conn.close()
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))

    actual_accepted, actual_refused = set(), set()
    for status, wid in ids.items():
        code, out = _run(["work-order", "pushed", wid], tmp_path)
        (actual_accepted if code == 0 else actual_refused).add(status)
        assert json.loads(out)["ok"] is (code == 0), (status, out)

    assert documented_accepted == actual_accepted, (documented_accepted, actual_accepted)
    assert documented_refused == actual_refused, (documented_refused, actual_refused)
    assert documented_accepted | documented_refused == set(WORK_ORDER_TRANSITIONS)

    code, out = _run(["work-order", "pushed", str(uuid.uuid4())], tmp_path)
    assert code != 0 and "not found" in json.loads(out)["error"]

    # Rust prints no usage for this command: `--help` is not a shape the router carries, so
    # Python's text above is the only text. The positive control shows the same router does
    # send the plain command to Rust.
    monkeypatch.delenv(ds_route.FORCE_ENV, raising=False)
    monkeypatch.setattr(ds_route, "find_binary", lambda _home: (Path("ds-rs"), "test"))
    monkeypatch.setattr(ds_route, "pack_catalog_reason", lambda: None)
    assert ds_route.resolve(["work-order", "pushed", ids["in_review"]])["implementation"] == "rust"
    assert ds_route.resolve(["work-order", "pushed", "--help"])["implementation"] == "python"


_CARRY_REASON = "These turned out to belong to the projection work, not this one."


def _carry(wid: str, task_ids: list[str], title: str, tmp_path: Path) -> dict:
    from core.work_orders.carry_over import carry_over

    return carry_over(
        work_order_id=wid,
        task_ids=task_ids,
        reason=_CARRY_REASON,
        title=title,
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )


def test_a_task_already_carried_is_refused_a_second_time(db, tmp_path, monkeypatch):
    """The same task could be carried again and again: the carried task kept reading
    'pending' on its source (its `task.deleted` event was stamped before the new work
    order's own events and so sat behind the projection cursor), and nothing else recorded
    that it had gone. Measured on a live authority: tasks carried twice, 2026-08-28 and
    2026-08-31. The second call must be refused, name where the task went, and create no
    second copy."""
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    one = _tasks_of(db, wid)[1][0]

    first = _carry(wid, [one], "First remainder", tmp_path)
    assert first["ok"] is True, first
    second = _carry(wid, [one], "Second remainder", tmp_path)

    assert second["ok"] is False, f"a task carried twice was accepted: {second}"
    assert first["carried_to"] in second["error"], second["error"]
    assert "Already carried" in second["error"], second["error"]
    assert second["already_carried"] == {one: first["carried_to"]}

    conn = sqlite3.connect(str(db))
    try:
        copies = conn.execute("SELECT COUNT(*) FROM business_tasks WHERE title = 'T1'").fetchone()[
            0
        ]
        titles = [r[0] for r in conn.execute("SELECT title FROM business_work_orders")]
    finally:
        conn.close()
    assert copies == 2, "the refused carry must not create a third copy (source row + one carried)"
    assert "Second remainder" not in titles, "the refused carry must not create a work order"


def test_a_task_already_carried_is_refused_even_if_the_projection_never_applied_it(
    db, tmp_path, monkeypatch
):
    """The refusal reads the carry RECORD, not the task row, so it holds when the row still
    says 'pending' (projection lag, or a failed event write)."""
    import spool.writer as _writer

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    one = _tasks_of(db, wid)[1][0]
    real = _writer.write_event

    def _drop_deletions(envelope):
        if envelope["event_type"] == "task.deleted":
            raise OSError("spool unwritable")
        return real(envelope)

    monkeypatch.setattr(_writer, "write_event", _drop_deletions)
    assert _carry(wid, [one], "First remainder", tmp_path)["ok"] is True
    assert dict((t, s) for t, _, s in _tasks_of(db, wid))[one] == "pending"

    second = _carry(wid, [one], "Second remainder", tmp_path)
    assert second["ok"] is False and "Already carried" in second["error"], second


def test_carried_task_is_marked_carried_on_the_source_work_order(db, tmp_path, monkeypatch):
    """One carry writes both sides: the source's task row stops being open work (status
    'deleted', the vocabulary's existing not-open state -- no new status), the event that
    did it names the destination, and the record on the source maps task -> destination."""
    from core.work_orders.carry_over import carried_destinations

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    kept, one, two = (t[0] for t in _tasks_of(db, wid))

    result = _carry(wid, [one, two], "Remainder", tmp_path)
    assert result["ok"] is True, result

    statuses = {t: s for t, _, s in _tasks_of(db, wid)}
    assert statuses[kept] == "pending"
    assert statuses[one] == statuses[two] == "deleted", statuses
    assert all(s == "pending" for _, _, s in _tasks_of(db, result["carried_to"]))

    conn = sqlite3.connect(str(db))
    try:
        events = conn.execute(
            "SELECT task_id, payload FROM business_canonical_events"
            " WHERE event_type = 'task.deleted'"
        ).fetchall()
    finally:
        conn.close()
    assert {t for t, _ in events} == {one, two}
    assert all(json.loads(p)["carried_to"] == result["carried_to"] for _, p in events)
    assert carried_destinations(wid, db_path=db) == {
        one: result["carried_to"],
        two: result["carried_to"],
    }


def test_a_second_carry_keeps_the_first_carry_recorded(db, tmp_path, monkeypatch):
    """The carry record is an upsert. A second carry of OTHER tasks that wrote only its own
    would erase the first carry's exemption, and the first tasks would block the close."""
    from core.work_orders.carry_over import carried_destinations

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=4, siblings=2)
    kept, one, two, three = (t[0] for t in _tasks_of(db, wid))

    first = _carry(wid, [one], "First remainder", tmp_path)
    second = _carry(wid, [two], "Second remainder", tmp_path)
    assert first["ok"] and second["ok"], (first, second)
    assert carried_destinations(wid, db_path=db) == {
        one: first["carried_to"],
        two: second["carried_to"],
    }

    # Carrying the rest would leave only the one task that was never carried: refused as
    # an abandonment only if it left NOTHING, so this must still be allowed ...
    third = _carry(wid, [three], "Third remainder", tmp_path)
    assert third["ok"] is True, third
    # ... and the last open task cannot then be carried: the deleted ones are not "remaining".
    last = _carry(wid, [kept], "Last remainder", tmp_path)
    assert last["ok"] is False and "abandonment" in last["error"], last

    _complete_all_tasks(db, wid)
    _, failures = _gate_failures(db, wid, tmp_path)
    assert "tasks_done" not in failures, failures


def test_a_carry_that_fails_halfway_records_what_it_moved(db, tmp_path, monkeypatch):
    """A carry that stopped after its first task left that task deleted on the source,
    present on the new work order and recorded nowhere: the close gate refused it forever,
    and a retry was told 'a completed task cannot be carried', which was untrue. The record
    is now written as each task moves, so the partial destination is named by it."""
    from core.work_orders import mutations
    from core.work_orders.carry_over import carried_destinations, carried_task_ids

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=4, siblings=2)
    _, one, two, _ = (t[0] for t in _tasks_of(db, wid))

    real = mutations.create_task
    calls = {"n": 0}

    def _fail_second(**kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            return {"ok": False, "error": "disk full"}
        return real(**kwargs)

    monkeypatch.setattr(mutations, "create_task", _fail_second)

    failed = _carry(wid, [one, two], "Partial remainder", tmp_path)
    assert failed["ok"] is False and "disk full" in failed["error"], failed
    partial = failed["partial_work_order"]
    assert partial in failed["error"]

    statuses = {t: s for t, _, s in _tasks_of(db, wid)}
    assert statuses[one] == "deleted" and statuses[two] == "pending", statuses
    # THE POINT: what moved is recorded, so the close gate exempts it and a retry can say so.
    assert carried_destinations(wid, db_path=db) == {one: partial}
    assert carried_task_ids(wid, db_path=db) == {one}
    assert [t for _, t, _ in _tasks_of(db, partial)] == ["T1"]
    assert failed["unmoved"] == [two]

    retry = _carry(wid, [one, two], "Retry remainder", tmp_path)
    assert retry["ok"] is False
    assert "Already carried" in retry["error"] and partial in retry["error"], retry["error"]
    assert "completed" not in retry["error"], retry["error"]

    # The task that did not move is still carriable, and nothing is lost or duplicated.
    rest = _carry(wid, [two], "Rest of it", tmp_path)
    assert rest["ok"] is True, rest
    assert carried_destinations(wid, db_path=db) == {one: partial, two: rest["carried_to"]}


def test_a_task_that_reads_deleted_with_no_record_is_not_called_completed(
    db, tmp_path, monkeypatch
):
    """The 'not open' refusal blamed a completed task for every task it refused. A task
    that is deleted without a carry record, or that is not on this work order at all, is
    neither, and the operator who is told otherwise looks in the wrong place."""
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    _, one, _ = (t[0] for t in _tasks_of(db, wid))
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE business_tasks SET status='deleted' WHERE task_id=?", (one,))
    conn.commit()
    conn.close()

    refused = _carry(wid, [one, "no-such-task"], "Nothing", tmp_path)
    assert refused["ok"] is False
    assert f"{one} (deleted)" in refused["error"], refused["error"]
    assert "no-such-task (not on this work order)" in refused["error"], refused["error"]
    assert "cannot be carried" in refused["error"] and "was removed some other way" in (
        refused["error"]
    )


def test_two_concurrent_carries_of_the_same_task_cannot_both_succeed(db, tmp_path, monkeypatch):
    """The refusal of a second carry read the record, then wrote much later, with nothing
    between: two carries of one task could both read 'not carried' and both create it. The
    first carry is held at the point it creates the work order until the second has either
    arrived there (the old behaviour, so both succeed) or been kept waiting (the lock)."""
    import threading

    from core.work_orders import mutations

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    one = _tasks_of(db, wid)[1][0]

    real = mutations.create_work_order
    arrived: list[int] = []
    both_in = threading.Event()
    guard = threading.Lock()

    def _meet(**kwargs):
        with guard:
            arrived.append(1)
            if len(arrived) == 2:
                both_in.set()
        both_in.wait(timeout=2.0)
        return real(**kwargs)

    monkeypatch.setattr(mutations, "create_work_order", _meet)

    results: list[dict | None] = [None, None]

    def _go(index: int) -> None:
        results[index] = _carry(wid, [one], f"Remainder {index}", tmp_path)

    threads = [threading.Thread(target=_go, args=(i,)) for i in (0, 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert all(r is not None for r in results), results
    winners = [r for r in results if r["ok"]]
    losers = [r for r in results if not r["ok"]]
    assert len(winners) == 1 and len(losers) == 1, f"both carries were accepted: {results}"
    assert "Already carried" in losers[0]["error"], losers[0]
    assert winners[0]["carried_to"] in losers[0]["error"]

    conn = sqlite3.connect(str(db))
    try:
        copies = conn.execute("SELECT COUNT(*) FROM business_tasks WHERE title = 'T1'").fetchone()[
            0
        ]
    finally:
        conn.close()
    assert copies == 2, "the task exists on more than the source and one destination"


def test_a_task_named_twice_in_one_call_is_carried_once(db, tmp_path, monkeypatch):
    """The same id named twice is one task. Without the dedupe the loop creates it twice on
    the new work order, and only the verifier's own test noticed it was gone."""
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    one = _tasks_of(db, wid)[1][0]

    result = _carry(wid, [one, one], "Remainder", tmp_path)

    assert result["ok"] is True, result
    assert [m["from_task_id"] for m in result["moved"]] == [one]
    assert [t for _, t, _ in _tasks_of(db, result["carried_to"])] == ["T1"]
    assert result["remaining_tasks"] == 2


def _stuck_authority(db: Path, tmp_path: Path, monkeypatch) -> tuple[str, str, str, dict, dict]:
    """Two carries from one work order made the way they were before DEF-1.

    Neither task's ``task.deleted`` reached the projection, so both still read 'pending' on
    the source; and the source's record is overwritten with only the second carry's task,
    as the upsert did, so the first task is named by its destination's record alone.
    Returns (work order, first task, second task, first carry, second carry).
    """
    import spool.writer as _writer

    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.carry_over import CARRY_KEY, CARRY_KIND, _carry_payload

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=4, siblings=2)
    _, one, two, _ = (t[0] for t in _tasks_of(db, wid))

    real = _writer.write_event

    def _drop_deletions(envelope):
        if envelope["event_type"] == "task.deleted":
            raise OSError("spool unwritable")
        return real(envelope)

    monkeypatch.setattr(_writer, "write_event", _drop_deletions)
    first = _carry(wid, [one], "First remainder", tmp_path)
    second = _carry(wid, [two], "Second remainder", tmp_path)
    monkeypatch.setattr(_writer, "write_event", real)
    assert first["ok"] and second["ok"], (first, second)

    record = _carry_payload(wid, db_path=db)
    record["moved"] = [m for m in record["moved"] if m["from_task_id"] == two]
    assert set_wo_artifact(wid, CARRY_KIND, json.dumps(record), instance_key=CARRY_KEY, db_path=db)
    return wid, one, two, first, second


def test_stuck_carried_tasks_are_found_and_repaired(db, tmp_path, monkeypatch):
    """Tasks carried before DEF-1 still read pending on their source. They are found by
    `ds work-order reconcile` and repaired by `ds work-order carry-repair`: a dry run, then
    --apply for what the source's record names, then --include-unrecorded for a task that
    only its destination's record names (a first carry the source's record forgot)."""
    from core.work_orders.carry_over import carried_task_ids, find_stuck_carries
    from core.work_orders.reconcile import find_drift

    wid, one, two, first, second = _stuck_authority(db, tmp_path, monkeypatch)
    status = lambda task: {t: s for t, _, s in _tasks_of(db, wid)}[task]  # noqa: E731
    assert status(one) == status(two) == "pending"

    stuck = {i["task_id"]: i for i in find_stuck_carries(db_path=db)}
    assert set(stuck) == {one, two}
    assert stuck[two]["basis"] == "recorded" and stuck[two]["carried_to"] == second["carried_to"]
    assert stuck[one]["basis"] == "destination_record"
    assert stuck[one]["carried_to"] == first["carried_to"]
    assert all(i["destination_copy_present"] for i in stuck.values())

    # reconcile reports it, and names the command; it changes nothing.
    drift = find_drift(db_path=db)
    assert {i["task_id"] for i in drift.stuck_carried_tasks} == {one, two}
    assert "carry-repair" in drift.render()

    code, out = _run(["work-order", "carry-repair"], tmp_path)
    dry = json.loads(out)
    assert code == 0 and dry["applied"] is False, out
    assert [i["task_id"] for i in dry["would_repair"]] == [two]
    assert [i["task_id"] for i in dry["skipped"]] == [one]
    assert status(one) == status(two) == "pending", "a dry run changed a row"

    code, out = _run(["work-order", "carry-repair", "--apply"], tmp_path)
    applied = json.loads(out)
    assert code == 0 and [i["task_id"] for i in applied["repaired"]] == [two], out
    assert status(two) == "deleted" and status(one) == "pending"

    code, out = _run(["work-order", "carry-repair", "--apply", "--include-unrecorded"], tmp_path)
    assert code == 0 and [i["task_id"] for i in json.loads(out)["repaired"]] == [one], out
    assert status(one) == "deleted"
    assert carried_task_ids(wid, db_path=db) == {one, two}, "the source's record must name both"

    assert find_stuck_carries(db_path=db) == []
    code, out = _run(["work-order", "carry-repair", "--apply"], tmp_path)
    assert code == 0 and json.loads(out)["found"] == 0, "a repair is not idempotent"


def test_a_stuck_carried_task_whose_destination_copy_is_gone_is_left_alone(
    db, tmp_path, monkeypatch
):
    """Repairing marks the source row moved. If the copy on the destination is not there,
    that row is the only one left, and removing it would lose the task."""
    from core.work_orders.carry_over import find_stuck_carries, repair_stuck_carries

    wid, one, two, _, second = _stuck_authority(db, tmp_path, monkeypatch)
    conn = sqlite3.connect(str(db))
    conn.execute("DELETE FROM business_tasks WHERE work_order_id = ?", (second["carried_to"],))
    conn.commit()
    conn.close()

    assert not any(
        i["destination_copy_present"] for i in find_stuck_carries(db_path=db) if i["task_id"] == two
    )
    result = repair_stuck_carries(
        source_root=tmp_path,
        dream_studio_home=tmp_path,
        include_destination_record=True,
        apply=True,
    )
    assert two not in {i["task_id"] for i in result["repaired"]}, result
    assert dict((t, s) for t, _, s in _tasks_of(db, wid))[two] == "pending"


# ── DEF-20: a carry that fails or is killed partway ends in a state the CLI can repair ──


class _Killed(BaseException):
    """A process killed mid-carry: nothing in the carry's own `except Exception` sees it."""


def _advised_command(text: str) -> list[str]:
    """The one `ds work-order carry-repair ...` command a piece of advice tells the operator to run.

    The advice is executed, not read: a command that is named but does not do what the text says is
    the defect this work order is about.
    """
    import re

    found = re.findall(r"`ds (work-order carry-repair[^`]*)`", text)
    assert len(found) == 1, f"the advice must name exactly one carry-repair command: {text}"
    return found[0].split()


def _record_writes(monkeypatch, *, fails_for, how: str = "returns False") -> None:
    """Make the carry record write fail for the work orders `fails_for` accepts.

    ``how`` is how a real failure shows: the write returns False (no artifact table, a locked
    database), or it raises. Every other work order's record is written for real.
    """
    from core.work_orders import artifacts

    real = artifacts.set_wo_artifact

    def _write(work_order_id, *args, **kwargs):
        if not fails_for(work_order_id):
            return real(work_order_id, *args, **kwargs)
        if how == "raises":
            raise OSError("disk I/O error")
        if how == "killed":
            raise _Killed()
        return False

    monkeypatch.setattr(artifacts, "set_wo_artifact", _write)


def test_a_failed_back_link_write_is_repairable_and_the_advice_is_true(db, tmp_path, monkeypatch):
    """The source's record landed, the new work order's did not.

    The advice said to re-run and pass the same task ids. A re-run is refused as already carried, and
    nothing repaired the missing record on the new work order, so a work order with tasks and no
    provenance stayed that way. The advice now names a command, and the command is run here, for
    this carry and for one made by the code that left the task already deleted on the source.
    """
    from core.work_orders.carry_over import _carry_payload, find_stuck_carries

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    one = _tasks_of(db, wid)[1][0]

    with monkeypatch.context() as patched:
        _record_writes(patched, fails_for=lambda work_order: work_order != wid)
        failed = _carry(wid, [one], "Remainder", tmp_path)
    assert failed["ok"] is False, failed
    new_wo = failed["carried_to"]
    error = failed["error"]
    assert _carry_payload(wid, db_path=db)["moved"], "the source's record should have landed"
    assert _carry_payload(new_wo, db_path=db) == {}, "the back-link write was meant to fail"

    # The advice does not tell the operator to do what is refused ...
    assert "re-run" not in error.lower(), error
    again = _carry(wid, [one], "Again", tmp_path)
    assert again["ok"] is False and "Already carried" in again["error"], again
    # ... it names the command that does repair it, and that command does.
    argv = _advised_command(error)
    assert "--apply" in argv, argv
    code, out = _run(argv, tmp_path)
    assert code == 0, out
    assert [m["from_task_id"] for m in _carry_payload(new_wo, db_path=db)["moved"]] == [one]
    assert _carry_payload(new_wo, db_path=db)["carried_from"] == wid
    assert {t: s for t, _, s in _tasks_of(db, wid)}[one] == "deleted"
    assert find_stuck_carries(db_path=db) == []
    code, out = _run(["work-order", "carry-repair", "--apply"], tmp_path)
    assert code == 0 and json.loads(out)["found"] == 0, out

    # The same gap as the earlier code left it: the task already deleted on the source.
    _, _, other = _scaffold(db, tasks=3, siblings=2)
    two = _tasks_of(db, other)[1][0]
    done = _carry(other, [two], "Remainder two", tmp_path)
    assert done["ok"] is True, done
    conn = sqlite3.connect(str(db))
    conn.execute(
        "DELETE FROM business_work_order_artifacts WHERE work_order_id = ?", (done["carried_to"],)
    )
    conn.commit()
    conn.close()
    assert {t: s for t, _, s in _tasks_of(db, other)}[two] == "deleted"
    gap = [i for i in find_stuck_carries(db_path=db) if i["task_id"] == two]
    assert (
        gap and gap[0]["destination_linked"] is False
    ), "a deleted row with no back-link is not clean"
    code, out = _run(["work-order", "carry-repair", "--apply"], tmp_path)
    assert code == 0 and [i["task_id"] for i in json.loads(out)["repaired"]] == [two], out
    assert [m["from_task_id"] for m in _carry_payload(done["carried_to"], db_path=db)["moved"]] == [
        two
    ]
    assert find_stuck_carries(db_path=db) == []


def test_a_failed_source_record_write_is_repairable_from_the_destination_record(
    db, tmp_path, monkeypatch
):
    """The new work order's record landed, the source's did not.

    The task then read deleted with no record on the source: a retry said it was removed some other
    way, `find_stuck_carries` skipped the deleted row so `carry-repair` could not help although the
    destination's record named the task, the text blamed the schema although the destination record
    had landed, and only `close --accept-structure` got out. Both ways the write fails (False, and
    raising) are run, and so is the state the earlier code left behind.
    """
    from core.work_orders.carry_over import (
        _carry_payload,
        carried_task_ids,
        find_stuck_carries,
        repair_stuck_carries,
    )

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    for how in ("returns False", "raises"):
        _, _, wid = _scaffold(db, tasks=3, siblings=2)
        one = _tasks_of(db, wid)[1][0]
        with monkeypatch.context() as patched:
            _record_writes(patched, fails_for=lambda work_order, w=wid: work_order == w, how=how)
            failed = _carry(wid, [one], f"Remainder {how}", tmp_path)
        assert failed["ok"] is False, failed
        error = failed["error"]
        new_wo = failed["carried_to"]
        assert [m["from_task_id"] for m in _carry_payload(new_wo, db_path=db)["moved"]] == [one]
        assert carried_task_ids(wid, db_path=db) == set(), "the source's write was meant to fail"

        # The real cause, not the schema: the artifact table is there and took the other write.
        assert "predates the artifact table" not in error, error
        assert wid in error and "record" in error, error
        if how == "raises":
            assert "OSError" in error and "disk I/O error" in error, error
        # The close gate would refuse, and the text says so rather than prescribing a re-run.
        assert "refuse to close" in error and "re-run" not in error.lower(), error

        # The task is still on the source, open, so carry-repair can see it; a retry is refused.
        assert {t: s for t, _, s in _tasks_of(db, wid)}[one] == "pending"
        again = _carry(wid, [one], "Again", tmp_path)
        assert again["ok"] is False and "Already carried" in again["error"], again
        stuck = [i for i in find_stuck_carries(db_path=db) if i["task_id"] == one]
        assert [i["basis"] for i in stuck] == ["destination_record"], stuck

        argv = _advised_command(error)
        assert "--include-unrecorded" in argv and "--apply" in argv, argv
        code, out = _run(argv, tmp_path)
        assert code == 0, out
        assert carried_task_ids(wid, db_path=db) == {one}
        assert {t: s for t, _, s in _tasks_of(db, wid)}[one] == "deleted"

    # The state the earlier code left: the task already deleted, the source's record absent.
    _, _, legacy = _scaffold(db, tasks=3, siblings=2)
    two = _tasks_of(db, legacy)[1][0]
    done = _carry(legacy, [two], "Remainder legacy", tmp_path)
    assert done["ok"] is True, done
    conn = sqlite3.connect(str(db))
    conn.execute("DELETE FROM business_work_order_artifacts WHERE work_order_id = ?", (legacy,))
    conn.commit()
    conn.close()
    assert {t: s for t, _, s in _tasks_of(db, legacy)}[two] == "deleted"
    assert carried_task_ids(legacy, db_path=db) == set()
    found = [i for i in find_stuck_carries(db_path=db) if i["task_id"] == two]
    assert [i["basis"] for i in found] == ["destination_record"], found

    dry = repair_stuck_carries(source_root=tmp_path, dream_studio_home=tmp_path, apply=True)
    assert two not in {
        i["task_id"] for i in dry["repaired"]
    }, "recorded on the source without being asked"
    assert carried_task_ids(legacy, db_path=db) == set()
    applied = repair_stuck_carries(
        source_root=tmp_path,
        dream_studio_home=tmp_path,
        include_destination_record=True,
        apply=True,
    )
    assert [i["task_id"] for i in applied["repaired"]] == [two], applied
    assert carried_task_ids(legacy, db_path=db) == {two}
    assert find_stuck_carries(db_path=db) == []


def test_a_kill_between_the_move_and_the_record_does_not_cause_a_third_copy(
    db, tmp_path, monkeypatch
):
    """A process killed after `create_task` and before the record left the task on the destination
    and pending on the source with nothing naming either, and a retry made a third copy. A retry now
    recognises the copy it made and adopts it. A kill after the records and before the delete leaves
    a record a retry is refused by, and `carry-repair` finishes it.
    """
    from core.work_orders import carry_over as carry_module
    from core.work_orders.carry_over import _carry_payload, find_stuck_carries

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))

    def _copies(title: str) -> int:
        conn = sqlite3.connect(str(db))
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM business_tasks WHERE title = ?", (title,)
            ).fetchone()[0]
        finally:
            conn.close()

    # 1. Killed before anything is recorded.
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    one = _tasks_of(db, wid)[1][0]
    with monkeypatch.context() as patched:
        _record_writes(patched, fails_for=lambda work_order: True, how="killed")
        with pytest.raises(_Killed):
            _carry(wid, [one], "Killed remainder", tmp_path)
    assert _copies("T1") == 2, "the source row and the copy the killed carry made"
    orphan_wo = _one(
        db,
        "SELECT work_order_id FROM business_tasks WHERE title = 'T1' AND work_order_id != ?",
        (wid,),
    )
    assert orphan_wo, "the killed carry left no copy to find"
    assert _carry_payload(wid, db_path=db) == {} and _carry_payload(orphan_wo, db_path=db) == {}

    retry = _carry(wid, [one], "Retry remainder", tmp_path)
    assert retry["ok"] is True, retry
    assert _copies("T1") == 2, "a retry after a kill made a third copy"
    assert retry["carried_to"] == orphan_wo and retry["adopted"] == [one], retry
    assert [t[0] for t in _tasks_of(db, orphan_wo)] == [retry["moved"][0]["to_task_id"]]
    assert {t: s for t, _, s in _tasks_of(db, wid)}[one] == "deleted"
    assert (
        _one(db, "SELECT COUNT(*) FROM business_work_orders WHERE title = ?", ("Retry remainder",))
        == 0
    ), "the retry started a second work order for the same carry"

    # 2. Killed after the records, before the source row is marked moved.
    _, _, wid2 = _scaffold(db, tasks=3, siblings=2)
    two = _tasks_of(db, wid2)[1][0]

    def _killed(**_kwargs):
        raise _Killed()

    with monkeypatch.context() as patched:
        patched.setattr(carry_module, "_emit_task_deleted", _killed)
        with pytest.raises(_Killed):
            _carry(wid2, [two], "Killed late", tmp_path)
    assert _copies("T1") == 4
    retry2 = _carry(wid2, [two], "Retry late", tmp_path)
    assert retry2["ok"] is False and "Already carried" in retry2["error"], retry2
    assert "carry-repair" in retry2["error"], "a retry should be told how to finish it"
    assert _copies("T1") == 4, "a retry made a third copy"
    assert [i["task_id"] for i in find_stuck_carries(db_path=db) if i["work_order_id"] == wid2] == [
        two
    ]
    code, out = _run(["work-order", "carry-repair", "--apply"], tmp_path)
    assert code == 0, out
    assert {t: s for t, _, s in _tasks_of(db, wid2)}[two] == "deleted"


def test_a_raising_create_task_and_the_repair_lock_are_pinned(db, tmp_path, monkeypatch):
    """Two behaviours nothing pinned: deleting either passed all 16 carry tests.

    A `create_task` that RAISES is a failed move like one that returns a refusal: the carry stops
    with the first task recorded and the second reported unmoved, instead of the exception leaving
    a half-made carry and no answer. And `carry-repair` takes the carry lock, so it cannot interleave
    its writes with a carry's.
    """
    from core.work_orders import carry_over as carry_module
    from core.work_orders import mutations
    from core.work_orders.carry_over import carried_destinations, repair_stuck_carries
    from core.work_orders.start_shared import _require_db

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    _, _, wid = _scaffold(db, tasks=4, siblings=2)
    _, one, two, _ = (t[0] for t in _tasks_of(db, wid))

    real = mutations.create_task
    calls = {"n": 0}

    def _raise_second(**kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("the writer fell over")
        return real(**kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(mutations, "create_task", _raise_second)
        failed = _carry(wid, [one, two], "Partial remainder", tmp_path)
    assert failed["ok"] is False, failed
    assert "RuntimeError" in failed["error"] and "the writer fell over" in failed["error"], failed
    assert failed["unmoved"] == [two] and [m["from_task_id"] for m in failed["moved"]] == [one]
    assert carried_destinations(wid, db_path=db) == {one: failed["partial_work_order"]}

    # The lock: a carry holds it while the repair is asked for, so the repair must wait and give up.
    wid2, one2, two2, _, _ = _stuck_authority(db, tmp_path, monkeypatch)
    monkeypatch.setattr(carry_module, "_LOCK_WAIT_SECONDS", 0.3)
    with carry_module._carry_lock(_require_db(tmp_path, tmp_path)):
        refused = repair_stuck_carries(source_root=tmp_path, dream_studio_home=tmp_path, apply=True)
    assert (
        refused["ok"] is False and "another carry-over is in progress" in refused["error"]
    ), refused
    assert {t: s for t, _, s in _tasks_of(db, wid2)}[
        two2
    ] == "pending", "a repair ran under a held lock"
    free = repair_stuck_carries(source_root=tmp_path, dream_studio_home=tmp_path, apply=True)
    assert [i["task_id"] for i in free["repaired"]] == [two2], free


def test_reconcile_output_matches_what_carry_repair_will_do(db, tmp_path, monkeypatch):
    """`reconcile` listed and counted rows `carry-repair` never repairs (the destination's copy is
    gone), always said `--apply`, and never named `--include-unrecorded` for the rows that need it.
    Its listing is compared here with what a dry run of `carry-repair` says it will do, for each row.
    """
    from core.work_orders.carry_over import repair_stuck_carries
    from core.work_orders.reconcile import find_drift

    wid, one, two, first, second = _stuck_authority(db, tmp_path, monkeypatch)

    def _dry_run() -> dict:
        return repair_stuck_carries(
            source_root=tmp_path, dream_studio_home=tmp_path, include_destination_record=False
        )

    def _section(text: str, header: str) -> str:
        """The lines of `text` after the line containing `header`, up to the next blank line."""
        lines = text.splitlines()
        start = next(i for i, line in enumerate(lines) if header in line)
        end = next((i for i in range(start, len(lines)) if not lines[i].strip()), len(lines))
        return "\n".join(lines[start:end])

    drift = find_drift(db_path=db)
    text = drift.render()
    dry = _dry_run()
    plain = {i["task_id"] for i in dry["would_repair"]}
    flagged = {i["task_id"] for i in dry["skipped"]}
    assert plain == {two} and flagged == {one}, dry
    # Every row it lists is one the dry run will touch, under the command that row needs.
    assert {i["task_id"] for i in drift.stuck_carried_tasks} == plain | flagged
    will = _section(text, "that carry-repair will finish")
    assert two[:8] in will and one[:8] not in will and "carry-repair --apply " in will, will
    needs_flag = _section(text, "only with --include-unrecorded")
    assert one[:8] in needs_flag and two[:8] not in needs_flag, needs_flag
    assert "carry-repair --apply --include-unrecorded" in needs_flag
    assert drift.total == 2

    # Now the copy of `two` is gone. carry-repair will not touch it, and reconcile says so
    # instead of counting it.
    conn = sqlite3.connect(str(db))
    conn.execute("DELETE FROM business_tasks WHERE work_order_id = ?", (second["carried_to"],))
    conn.commit()
    conn.close()
    drift = find_drift(db_path=db)
    text = drift.render()
    dry = _dry_run()
    assert {i["task_id"] for i in dry["would_repair"]} == set(), dry
    assert {i["task_id"] for i in dry["skipped"]} == {one, two}
    assert {i["task_id"] for i in drift.stuck_carried_tasks} == {
        one
    }, "listed a row it will not repair"
    assert {i["task_id"] for i in drift.unrepairable_carried_tasks} == {two}
    assert drift.total == 1, "a row carry-repair never repairs was counted"
    cannot = _section(text, "that carry-repair will not touch")
    assert two[:8] in cannot and "copy" in cannot and one[:8] not in cannot, text
    assert "--include-unrecorded" in text


def test_a_database_path_containing_a_hash_is_not_read_as_clean(db, tmp_path, monkeypatch):
    """`find_stuck_carries` (and `find_drift`) opened `file:{path}?mode=ro` with the path unescaped,
    so everything after a `#` was read as a URI fragment, the open failed, and the failure was
    swallowed into an empty list that looks clean.
    """
    from core.work_orders.carry_over import find_stuck_carries
    from core.work_orders.reconcile import find_drift

    _stuck_authority(db, tmp_path, monkeypatch)
    expected = {i["task_id"] for i in find_stuck_carries(db_path=db)}
    assert len(expected) == 2

    copy = tmp_path / "state #1 & 100%" / "studio.db"
    copy.parent.mkdir()
    source = sqlite3.connect(str(db))
    target = sqlite3.connect(str(copy))
    source.backup(target)
    target.close()
    source.close()

    assert {i["task_id"] for i in find_stuck_carries(db_path=copy)} == expected
    assert {i["task_id"] for i in find_drift(db_path=copy).stuck_carried_tasks} == expected


def test_a_work_order_that_is_both_a_destination_and_a_source_keeps_both_links(
    db, tmp_path, monkeypatch
):
    """Each work order has ONE carry record. Carry A->D and then one of D's own tasks D->E (the move
    "Already carried" recommends) and D's record holds entries of both kinds, under a `carried_from`
    that can name only one. Reading it made A's two finished tasks permanently "stuck" with the back-link
    on D "missing", and `carry-repair --include-unrecorded` never converged (found stayed 1, repaired 1,
    each run rewriting D's record). Links are now found by the carried task's id, so chains of any
    length are clean when whole, and a broken link in one is repaired once.
    """
    from core.work_orders.carry_over import (
        _carry_payload,
        carried_task_ids,
        find_stuck_carries,
    )
    from core.work_orders.reconcile import find_drift

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))

    def _clean() -> None:
        assert find_stuck_carries(db_path=db) == []
        assert find_drift(db_path=db).total == 0
        code, out = _run(
            ["work-order", "carry-repair", "--apply", "--include-unrecorded"], tmp_path
        )
        assert code == 0 and json.loads(out)["found"] == 0, out

    # A -> D, then D -> E (two hops, the reported case).
    _, _, a = _scaffold(db, tasks=6, siblings=2)
    ids = [t[0] for t in _tasks_of(db, a)]
    first = _carry(a, ids[1:3], "D", tmp_path)
    d = first["carried_to"]
    second = _carry(d, [_tasks_of(db, d)[0][0]], "E", tmp_path)
    assert first["ok"] and second["ok"], (first, second)
    _clean()

    # A 3-hop chain: A -> D (4), D -> E (3), E -> F (1).
    _, _, a = _scaffold(db, tasks=7, siblings=2)
    ids = [t[0] for t in _tasks_of(db, a)]
    d = _carry(a, ids[1:5], "D3", tmp_path)["carried_to"]
    d_ids = [t[0] for t in _tasks_of(db, d)]
    e = _carry(d, d_ids[1:], "E3", tmp_path)["carried_to"]
    e_ids = [t[0] for t in _tasks_of(db, e)]
    f = _carry(e, e_ids[:1], "F3", tmp_path)
    assert f["ok"], f
    _clean()
    # The close gate still reads each work order's own carried tasks from its one record.
    assert set(ids[1:5]) <= carried_task_ids(a, db_path=db)
    assert set(d_ids[1:]) <= carried_task_ids(d, db_path=db)
    assert set(e_ids[:1]) <= carried_task_ids(e, db_path=db)

    # A broken link in the middle is reported once and repaired once, whatever it was.
    conn = sqlite3.connect(str(db))
    conn.execute("DELETE FROM business_work_order_artifacts WHERE work_order_id = ?", (d,))
    conn.commit()
    conn.close()
    found = find_stuck_carries(db_path=db)
    assert {i["task_id"] for i in found} == set(ids[1:5]) | set(d_ids[1:])
    assert {i["task_id"] for i in found if i["basis"] == "recorded"} == set(ids[1:5])
    for argv in (
        ["work-order", "carry-repair", "--apply", "--include-unrecorded"],
        ["work-order", "carry-repair", "--apply", "--include-unrecorded"],
    ):
        code, out = _run(argv, tmp_path)
        assert code == 0, out
    assert json.loads(out)["found"] == 0, f"carry-repair did not converge on a chain: {out}"
    _clean()
    assert set(ids[1:5]) <= {m["from_task_id"] for m in _carry_payload(d, db_path=db)["moved"]}
    assert set(d_ids[1:]) <= carried_task_ids(d, db_path=db)
    assert {m["from_task_id"] for m in _carry_payload(f["carried_to"], db_path=db)["moved"]} == set(
        e_ids[:1]
    )


def test_a_retry_is_not_promised_a_repair_carry_repair_will_not_make(db, tmp_path, monkeypatch):
    """A carry killed after both records and before the source row is marked moved, then the copy
    deleted by hand: a retry said `carry-repair --apply` finishes it, and carry-repair skipped the row
    ("the copy on the destination is not there") so the task stayed pending. Whatever command the
    retry's text names is run, and what it says must be what happens; a row carry-repair skips is
    described as one it will not touch, with what resolves it.
    """
    from core.work_orders import carry_over as carry_module

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))

    def _killed(**_kwargs):
        raise _Killed()

    def _status(work_order: str, task: str) -> str:
        return {t: s for t, _, s in _tasks_of(db, work_order)}[task]

    for copy_gone in (False, True):
        _, _, wid = _scaffold(db, tasks=3, siblings=2)
        one = _tasks_of(db, wid)[1][0]
        with monkeypatch.context() as patched:
            patched.setattr(carry_module, "_emit_task_deleted", _killed)
            with pytest.raises(_Killed):
                _carry(wid, [one], f"Killed {copy_gone}", tmp_path)
        dest = _one(
            db,
            "SELECT work_order_id FROM business_work_orders WHERE description LIKE ?",
            (f"Carried out of work order {wid} on %",),
        )
        if copy_gone:
            conn = sqlite3.connect(str(db))
            conn.execute("DELETE FROM business_tasks WHERE work_order_id = ?", (dest,))
            conn.commit()
            conn.close()

        retry = _carry(wid, [one], "Retry", tmp_path)
        assert retry["ok"] is False and "Already carried" in retry["error"], retry
        error = retry["error"]
        if copy_gone:
            assert "carry-repair --apply" not in error, "promised a repair that is skipped"
            assert "will not touch" in error and "copy on the destination is not there" in error
            assert "add-task" not in error and f"task-done {wid} {one}" in error, error
            for flags in (["--apply"], ["--apply", "--include-unrecorded"]):
                code, out = _run(["work-order", "carry-repair", *flags], tmp_path)
                assert code == 0, out
                assert one in {i["task_id"] for i in json.loads(out)["skipped"]}, out
            assert (
                _status(wid, one) == "pending"
            ), "what the text says carry-repair skips, it changed"
        else:
            argv = _advised_command(error)
            code, out = _run(argv, tmp_path)
            assert code == 0, out
            assert _status(wid, one) == "deleted", "the named command did not finish the carry"


def _advised_commands(text: str) -> list[list[str]]:
    """Every `ds ...` command a piece of advice names (placeholders such as <that work order> excluded)."""
    import re

    return [c.split() for c in re.findall(r"`ds ([^`<]+)`", text)]


def test_every_command_the_retry_advice_names_clears_the_state(db, tmp_path, monkeypatch):
    """The retry's "Already carried" text named commands by hand-written belief. Each state it is
    shown for is built here, with and without the destination's copy, and EVERY command the text
    names is run: the state must then be cleared (`find_stuck_carries` no longer reports the task and
    a second retry no longer says the carry is unfinished). A command that leaves it reported, such as
    re-creating the copy with add-task (the record still points at the deleted one), fails this.
    """
    from core.work_orders import carry_over as carry_module
    from core.work_orders.carry_over import find_stuck_carries

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))

    def _killed(**_kwargs):
        raise _Killed()

    def _reported(task: str) -> list[dict]:
        return [i for i in find_stuck_carries(db_path=db) if i["task_id"] == task]

    def _destination(wid: str) -> str:
        return _one(
            db,
            "SELECT work_order_id FROM business_work_orders WHERE description LIKE ?",
            (f"Carried out of work order {wid} on %",),
        )

    def _build(state: str) -> tuple[str, str, str]:
        _, _, wid = _scaffold(db, tasks=3, siblings=2)
        one = _tasks_of(db, wid)[1][0]
        with monkeypatch.context() as patched:
            if state == "both records, row open":
                patched.setattr(carry_module, "_emit_task_deleted", _killed)
                with pytest.raises(_Killed):
                    _carry(wid, [one], "Killed", tmp_path)
            else:
                _record_writes(
                    patched,
                    fails_for=(
                        (lambda work_order: work_order != wid)
                        if state == "source record only"
                        else (lambda work_order: work_order == wid)
                    ),
                )
                assert _carry(wid, [one], "Half", tmp_path)["ok"] is False
        return wid, one, _destination(wid)

    states = ("both records, row open", "source record only", "destination record only")
    for state in states:
        for copy_gone in (False, True):
            wid, one, dest = _build(state)
            if copy_gone:
                conn = sqlite3.connect(str(db))
                conn.execute("DELETE FROM business_tasks WHERE work_order_id = ?", (dest,))
                conn.commit()
                conn.close()
            where = f"{state}, copy {'gone' if copy_gone else 'present'}"
            before = _reported(one)
            assert before and before[0]["destination_copy_present"] is (not copy_gone), where

            retry = _carry(wid, [one], "Retry", tmp_path)
            assert retry["ok"] is False and "Already carried" in retry["error"], (where, retry)
            commands = _advised_commands(retry["error"])
            assert commands, f"{where}: the text names nothing to do: {retry['error']}"
            assert not any("add-task" in " ".join(c) for c in commands), (where, commands)
            for command in commands:
                if command[1] == "carry-repair":
                    flagged = "--include-unrecorded" in command
                    assert flagged == (state == "destination record only"), (where, command)
                code, out = _run(command, tmp_path)
                assert code == 0, (where, command, out)
            assert _reported(one) == [], f"{where}: the named commands left it reported: {commands}"
            again = _carry(wid, [one], "Retry again", tmp_path)
            assert again["ok"] is False and "unfinished" not in again["error"], (where, again)

    # Nothing recorded and the copy deleted: there is no carry to finish, so a retry just carries.
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    one = _tasks_of(db, wid)[1][0]
    with monkeypatch.context() as patched:
        _record_writes(patched, fails_for=lambda work_order: True, how="killed")
        with pytest.raises(_Killed):
            _carry(wid, [one], "Killed early", tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("DELETE FROM business_tasks WHERE work_order_id = ?", (_destination(wid),))
    conn.commit()
    conn.close()
    retry = _carry(wid, [one], "Fresh", tmp_path)
    assert retry["ok"] is True and "adopted" not in retry, retry
    assert _reported(one) == []

    # A row already deleted whose copy is gone and whose back-link is missing is lost work.
    # Nothing recovers it, so the text names no command and says it stays listed.
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    one = _tasks_of(db, wid)[1][0]
    done = _carry(wid, [one], "Lost", tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "DELETE FROM business_work_order_artifacts WHERE work_order_id = ?", (done["carried_to"],)
    )
    conn.execute("DELETE FROM business_tasks WHERE work_order_id = ?", (done["carried_to"],))
    conn.commit()
    conn.close()
    retry = _carry(wid, [one], "Retry lost", tmp_path)
    assert retry["ok"] is False and "stays listed" in retry["error"], retry
    assert _advised_commands(retry["error"]) == []
    assert _reported(one), "lost work must stay visible"


def test_the_copy_lookup_survives_cycles_hand_edits_and_chains(db, tmp_path, monkeypatch):
    """Cases the chain work left unpinned: a cyclic record must not recurse for ever; a copy hand-marked
    'deleted' is not alive; a retry of A's task after D has carried on must still be refused (D's record
    then names it under D's own `carried_from`).
    """
    import spool.writer as _writer

    from core.work_orders.artifacts import set_wo_artifact
    from core.work_orders.carry_over import (
        CARRY_KEY,
        CARRY_KIND,
        _carry_payload,
        find_stuck_carries,
    )

    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "events"))
    real = _writer.write_event

    def _drop_deletions(envelope):
        if envelope["event_type"] == "task.deleted":
            raise OSError("spool unwritable")
        return real(envelope)

    # (d) A copy marked deleted by hand, with no onward link, is gone, not alive.
    _, _, wid = _scaffold(db, tasks=3, siblings=2)
    one = _tasks_of(db, wid)[1][0]
    with monkeypatch.context() as patched:
        patched.setattr(_writer, "write_event", _drop_deletions)
        done = _carry(wid, [one], "Hand", tmp_path)
    copy = done["moved"][0]["to_task_id"]
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE business_tasks SET status = 'deleted' WHERE task_id = ?", (copy,))
    conn.commit()
    conn.close()
    item = next(i for i in find_stuck_carries(db_path=db) if i["task_id"] == one)
    assert item["destination_copy_present"] is False, item

    # (a) A cyclic onward chain terminates and reads as gone.
    payload = _carry_payload(done["carried_to"], db_path=db)
    payload["moved"].append(
        {"from_task_id": copy, "to_task_id": copy, "carried_to": done["carried_to"]}
    )
    assert set_wo_artifact(
        done["carried_to"], CARRY_KIND, json.dumps(payload), instance_key=CARRY_KEY, db_path=db
    )
    item = next(i for i in find_stuck_carries(db_path=db) if i["task_id"] == one)
    assert item["destination_copy_present"] is False, item

    # (b) A's task carried to D with the deletion never applied, then D carries on, then A's own record
    # is lost: D's record now has carried_from=D yet still names A's task, and a retry must be refused.
    _, _, a = _scaffold(db, tasks=6, siblings=2)
    ids = [t[0] for t in _tasks_of(db, a)]
    with monkeypatch.context() as patched:
        patched.setattr(_writer, "write_event", _drop_deletions)
        first = _carry(a, ids[1:3], "D", tmp_path)
    d = first["carried_to"]
    assert _carry(d, [_tasks_of(db, d)[0][0]], "E", tmp_path)["ok"]
    assert _carry_payload(d, db_path=db)["carried_from"] == d
    conn = sqlite3.connect(str(db))
    conn.execute("DELETE FROM business_work_order_artifacts WHERE work_order_id = ?", (a,))
    conn.commit()
    conn.close()
    copies = sqlite3.connect(str(db)).execute("SELECT COUNT(*) FROM business_tasks").fetchone()[0]
    retry = _carry(a, [ids[1]], "Third copy", tmp_path)
    assert retry["ok"] is False and "Already carried" in retry["error"], retry
    assert (
        sqlite3.connect(str(db)).execute("SELECT COUNT(*) FROM business_tasks").fetchone()[0]
        == copies
    )
