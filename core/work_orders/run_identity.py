"""Who authored a work order, and whether the run that tests it may certify it.

Operator directive (2026-08-20, restated 2026-12-30): tests and evals are always run by a
different agent than the one that authored them -- enforced in the harness, not left as
guidance. Every check result already records its runner (``verify_executor._runner_identity``);
this module supplies the other half, the AUTHOR, and the comparison.

THE MODEL. A *launched run* is a run the harness started. The harness gives it a run id in the
environment (``DS_RUN_ID``), and every authority write that starts, completes or closes a task
or work order stamps that id on the event it emits (``trace.author_run``). A write made outside
any launched run is stamped ``unknown`` -- never omitted: an absent stamp reads as "nobody
asked", an explicit ``unknown`` reads as "asked, and nobody could say".

LINEAGE IS IN THE ID. A run launched from inside another run gets ``<parent>/<suffix>``; a run
launched from outside any run gets ``r-<suffix>``. So "is this runner independent of that
author" is a prefix test and needs no registry: a verifier launched by the author is the
author's descendant, and an author cannot launder its own run into an independent one by
launching a child to run the tests. Siblings under a common orchestrator are independent.

THE AUTHOR SET of a work order is derived from the ``task.started`` / ``task.completed``
events of its tasks. It is UNKNOWN -- and a close that depends on it refuses -- when there is no
such event, when any of them is stamped ``unknown`` (or predates the stamp), or when a task that
is done has no stamped completion.

WHAT THIS DOES NOT DO, stated so nobody reads more into it. It governs launched runs only: a
mutation made outside one is author ``unknown``, which REFUSES rather than passes, but it is not
attributed to anyone. The run id is an environment variable, so a program running as the same
user can set, unset or invent one; like the owner challenge, this stops an agent that skips the
instruction, it is not a security boundary. Commits are not attributed to runs (only to work
orders, see ``range_attribution``), so a run that pushed a commit but never started or completed
a task is not in the author set.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.verified_runs.run_id import (
    RUN_ID_ENV,
    UNKNOWN,
    current_run,
    is_same_or_descendant,
    new_run_id,
)

#: The check kinds whose text the work order's author wrote, so whose passing certifies nothing
#: unless someone else ran it. A SQL-CHECK is a query chosen by whoever added the task; it is
#: as much the author's test as a TEST-CHECK is.
_AUTHORED_CHECK_KINDS = ("TEST-CHECK", "SQL-CHECK")


def _certifies(check: dict[str, Any]) -> bool:
    """A check that RAN AND PASSED, of a kind the author wrote.

    A TEST-CHECK says whether it ran (``executed``; an unaddressed one did not). A SQL-CHECK has no
    such state: a result that exists was run, in the process that is judging the gate.
    """
    if check.get("kind") not in _AUTHORED_CHECK_KINDS or not check.get("passed"):
        return False
    return bool(check.get("executed")) or check.get("kind") == "SQL-CHECK"


def _runner_of(check: dict[str, Any]) -> str:
    """The run that ran this check. A SQL-CHECK runs in the gate's own process, so that run."""
    stamped = (check.get("runner") or {}).get("run")
    if stamped:
        return str(stamped)
    return current_run() if check.get("kind") == "SQL-CHECK" else UNKNOWN


@contextmanager
def launched_run(run_id: str | None = None) -> Iterator[str]:
    """Run the enclosed code AS a freshly launched run, restoring the environment after."""
    run_id = run_id or new_run_id()
    previous = os.environ.get(RUN_ID_ENV)
    os.environ[RUN_ID_ENV] = run_id
    try:
        yield run_id
    finally:
        if previous is None:
            os.environ.pop(RUN_ID_ENV, None)
        else:
            os.environ[RUN_ID_ENV] = previous


def author_trace(actor: str | None = None) -> dict[str, str]:
    """The trace keys every authority write that starts, completes or closes work carries."""
    trace = {"author_run": current_run()}
    if actor:
        trace["mcp_client"] = actor
    return trace


@dataclass
class AuthorSet:
    runs: frozenset[str] = frozenset()
    #: Why the set cannot be trusted, or None when it can.
    unknown_reason: str | None = None
    notes: list[str] = field(default_factory=list)


def authors_of(conn: Any, work_order_id: str) -> AuthorSet:
    """Derive the work order's author set from its task events."""
    from core.work_orders.task_status import TASK_DONE_STATUSES, sql_placeholders

    try:
        events = conn.execute(
            "SELECT event_type, task_id, json_extract(trace, '$.author_run')"
            " FROM business_canonical_events"
            " WHERE work_order_id = ? AND event_type IN ('task.started', 'task.completed')",
            (work_order_id,),
        ).fetchall()
        done = [
            r[0]
            for r in conn.execute(
                "SELECT task_id FROM business_tasks WHERE work_order_id = ?"
                f" AND status IN ({sql_placeholders(TASK_DONE_STATUSES)})",
                (work_order_id, *TASK_DONE_STATUSES),
            ).fetchall()
        ]
    except Exception as exc:  # noqa: BLE001 - an unreadable record is an unknown author
        return AuthorSet(unknown_reason=f"the task events could not be read ({exc})")

    if not events:
        return AuthorSet(
            unknown_reason="no task of this work order has a recorded start or completion event"
        )
    runs: set[str] = set()
    unstamped = 0
    for _event_type, _task_id, author in events:
        if not author or author == UNKNOWN:
            unstamped += 1
        else:
            runs.add(str(author))
    if unstamped:
        return AuthorSet(
            runs=frozenset(runs),
            unknown_reason=(
                f"{unstamped} task start/completion event(s) were made outside any launched run"
                " (author unknown), or predate the author stamp"
            ),
        )
    completed = {t for et, t, _a in events if et == "task.completed"}
    missing = [t for t in done if t not in completed]
    if missing:
        return AuthorSet(
            runs=frozenset(runs),
            unknown_reason=f"{len(missing)} done task(s) have no recorded completion event",
        )
    return AuthorSet(runs=frozenset(runs))


def independence_failures(
    checks: list[dict[str, Any]], authors: AuthorSet, work_order_id: str, gate: str
) -> list[str]:
    """Why the passing checks in ``checks`` may not certify the work order (empty: they may).

    One reason per distinct problem, each saying which side is unknown and how to fix it. The
    only way past it is the operator's own override (``close --force`` with the owner's answer,
    or an operator-message close), which records an event; there is no argument for an agent to
    pass.
    """
    # Only a check that RAN AND PASSED certifies anything, so only those are held to this rule:
    # a failing check already blocks, and its own message is the one the author needs to read.
    executed = [c for c in checks if _certifies(c)]
    if not executed:
        return []
    fix = (
        f"run the checks in a separate launched verifier run: `ds work-order verify-run"
        f" {work_order_id}` (its own run id, never one launched from an author)"
    )
    reasons: list[str] = []
    runners = sorted({_runner_of(c) for c in executed})
    if UNKNOWN in runners:
        reasons.append(
            f"{gate}: the RUNNER is unknown -- these checks were run outside any launched"
            f" run, so nothing says they were not run by the author; {fix}"
        )
    if authors.unknown_reason:
        reasons.append(
            f"{gate}: the AUTHOR is unknown -- {authors.unknown_reason}, so no runner can be"
            " shown to be someone else. Work done outside a launched run cannot be certified by"
            " execution; only the operator can close it (ds work-order close --force with the"
            " owner's answer, or an operator-message close)"
        )
        return reasons
    clashes = sorted(
        {r for r in runners if r != UNKNOWN for a in authors.runs if is_same_or_descendant(r, a)}
    )
    if clashes:
        reasons.append(
            f"{gate}: the runner {', '.join(clashes)} is an author of this work order (or"
            f" was launched by one); tests are run by a different agent than the one that wrote"
            f" them -- {fix}"
        )
    return reasons


def refusals_for(
    results: dict[str, list[dict[str, Any]]],
    conn_or_path: Any,
    work_order_id: str,
    *,
    gate: str = "executable_ac",
) -> list[str]:
    """``independence_failures`` over an ``run_executable_checks`` mapping, reading the authority."""
    checks = [c for per_task in results.values() for c in per_task]
    if not any(_certifies(c) for c in checks):
        return []
    if isinstance(conn_or_path, (str, Path)):
        from core.config.sqlite_readonly import connect_read_only

        conn = connect_read_only(Path(conn_or_path))
        try:
            authors = authors_of(conn, work_order_id)
        finally:
            conn.close()
    else:
        authors = authors_of(conn_or_path, work_order_id)
    return independence_failures(checks, authors, work_order_id, gate)
