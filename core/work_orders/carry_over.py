"""Close a mis-scoped work order at its true scope, and carry the rest somewhere honest.

Task 3 of WO-WO-LIFECYCLE-SURFACE, and it is deliberately narrow.

WHAT THIS IS NOT FOR. Operator ruling 2026-08-26: carry-over is not "I want to work on
something else". Tasks that belong to a work order stay on it, and you switch work orders
instead -- the ready set exists so that switching is possible without abandoning anything.

WHAT IT IS FOR: a genuine SCOPE change. The remaining tasks turned out to belong to
different work, or the work order was mis-scoped when it was authored. Today the only ways
to express that are ``--force`` (which pollutes the bypass audit with something that is not
a bypass) or cancelling the tasks (which is a lie -- the work still needs doing).

THE DANGER, NAMED BY THE CODE THIS SITS NEXT TO. ``verify_gaps`` refuses to spawn a sibling
work order for a gap in open work, because "spawning a sibling declares the reviewed work
order complete and re-homes its remainder -- routing AROUND the tasks_done gate that
already refuses to close a work order with open tasks." Carry-over is that exact shape. The
difference cannot be intent, which no gate can read, so it is these four properties:

  1. A recorded REASON, substantive enough to weigh later.
  2. Something must REMAIN. A work order that carries everything away was not re-scoped, it
     was abandoned -- and closing it would assert that work happened when none did.
  3. The split is recorded on BOTH work orders, so neither side is a dead end.
  4. tasks_done still runs. A carried task stops blocking ONLY because the split is
     recorded; delete a task with no record and the gate refuses exactly as before. That
     is what keeps this from becoming the bypass it resembles.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CARRY_KIND = "report"
CARRY_KEY = "carry_over"

_MIN_REASON = 20


def _carry_payload(work_order_id: str, *, db_path: Path) -> dict[str, Any]:
    from .artifacts import get_wo_artifact

    raw = get_wo_artifact(work_order_id, CARRY_KIND, instance_key=CARRY_KEY, db_path=db_path)
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def carried_destinations(work_order_id: str, *, db_path: Path) -> dict[str, str]:
    """Task id -> the work order it was carried to, as this work order recorded it.

    An entry written before each entry named its own destination falls back to the
    record's top-level ``carried_to``, which was then the only destination there was.
    """
    payload = _carry_payload(work_order_id, db_path=db_path)
    fallback = payload.get("carried_to") or ""
    return {
        entry["from_task_id"]: entry.get("carried_to") or fallback
        for entry in payload.get("moved", [])
        if isinstance(entry, dict) and entry.get("from_task_id")
    }


def carried_task_ids(work_order_id: str, *, db_path: Path) -> set[str]:
    """Task ids this work order recorded as carried to another work order.

    The close gate consults this rather than the task's status. A task whose row says
    'deleted' with no carry record still blocks the close -- otherwise deleting tasks
    would become a way to close a work order with its work undone, which is the lie this
    whole mechanism exists to avoid.
    """
    return set(carried_destinations(work_order_id, db_path=db_path))


class CarryBusy(RuntimeError):
    """Another carry (or a repair) holds the carry lock and did not let go in time."""


# A carry creates a work order and a task per moved task, each of which writes an event and
# ticks the projection, so a second caller waiting its turn can wait a while.
_LOCK_WAIT_SECONDS = 60.0


@contextmanager
def _carry_lock(db_path: Path) -> Iterator[None]:
    """One carry at a time per authority, held by the operating system.

    THE REFUSAL OF A SECOND CARRY IS A READ FOLLOWED, MUCH LATER, BY A WRITE. Two carries
    of the same task could both read "not carried yet" before either wrote its record, and
    both then created the task on a work order of their own. The check and everything it
    guards have to sit inside one critical section; SQLite cannot be that section here
    because the carry writes through several connections of its own (the work order, each
    task, the projection tick), so the lock is the operating system's, as for the other
    one-writer-at-a-time records in this repository.

    The lock is per authority, not per task: carries are rare and slow, and a lock that
    named tasks would still need the check-then-claim it exists to replace.
    """
    from core.verified_runs.filelock import exclusive

    lock = db_path.with_name(db_path.name + ".carry.lock")
    with exclusive(
        lock,
        _LOCK_WAIT_SECONDS,
        lambda why: CarryBusy(f"another carry-over is in progress: {why}"),
    ):
        yield


def _open_tasks(conn: sqlite3.Connection, work_order_id: str) -> dict[str, sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return {
        row["task_id"]: row
        for row in conn.execute(
            "SELECT task_id, title, description, acceptance_criteria, status"
            " FROM business_tasks WHERE work_order_id = ?"
            "   AND status NOT IN ('complete', 'cancelled', 'deleted')",
            (work_order_id,),
        ).fetchall()
    }


def _recovery_advice(
    work_order_id: str,
    new_wo_id: str,
    *,
    stored_from: bool,
    detail: str,
    unmoved: list[str] | None = None,
) -> str:
    """What the operator can actually do, once the tasks have already moved.

    THE OLD ADVICE COULD NOT WORK. It said "Re-run this carry-over once the authority is
    writable; it is idempotent." It is not idempotent: by this point ``_emit_task_deleted``
    has fired AND called ``sync_tick()``, so the tasks read as ``deleted`` and
    ``_open_tasks`` filters them out -- a re-run answers "Not open tasks on this work
    order". And if the projection has not ticked yet, a re-run creates a SECOND work order
    and duplicates every task. Either way the instruction leads into a dead end with the
    work already gone. An independent review found it (WO b302834b task e3df6209).

    So the advice names the two states that actually exist and the command for each. It
    does not offer a re-run.
    """
    head = (
        f"The tasks were moved to {new_wo_id} but {detail}. The close gate reads the "
        f"carry-over record to exempt them, so {work_order_id} would refuse to close with "
        f"the work already gone."
    )
    if unmoved:
        head += (
            f" The carry stopped there: {', '.join(unmoved)} were NOT moved and are still "
            f"open on {work_order_id}."
        )
    if stored_from:
        return (
            f"{head} The record DID land on {work_order_id}, so its close is not blocked "
            f"-- what is missing is the back-link on {new_wo_id}, which leaves that work "
            f"order without provenance. Record it with "
            f'`ds work-order add-task {new_wo_id} --title "..."` context, or re-run once '
            f"the authority accepts writes and pass the same task ids; the original side "
            f"is an upsert and will not duplicate."
        )
    return (
        f"{head} DO NOT re-run this command: the tasks are already deleted from "
        f"{work_order_id}, so a re-run either reports them as not-open or creates a second "
        f"work order and duplicates them. The tasks exist on {new_wo_id} and that work "
        f"order is usable now. To close {work_order_id}, either finish the remaining tasks "
        f"and let tasks_done pass on its own, or record why with "
        f'`ds work-order close {work_order_id} --accept-structure "<reason>"` once the '
        f"authority is writable."
    )


def _partial_advice(
    work_order_id: str,
    new_wo_id: str,
    task_id: str,
    made: dict[str, Any],
    moved: list[dict[str, str]],
    unmoved: list[str],
) -> str:
    """What a carry that stopped partway left behind, and how to finish it.

    The tasks that moved before the failure are already deleted from the source and are
    recorded on it, so naming one of them again is refused with where it went -- which is
    the true answer, where the old retry message said a "completed task cannot be carried".
    """
    head = f"Could not re-create task {task_id} on {new_wo_id}: {made}."
    if not moved:
        return (
            f"{head} Nothing was moved, so nothing is recorded and {work_order_id} is "
            f"unchanged; {new_wo_id} is an empty work order left behind and can be ignored. "
            f"Retry once the cause is fixed."
        )
    done = ", ".join(entry["from_task_id"] for entry in moved)
    return (
        f"{head} {len(moved)} task(s) had already moved to {new_wo_id} and are recorded "
        f"on both work orders: {done}. {new_wo_id} is therefore a PARTIAL destination, not "
        f"an empty one. Naming any of those again is refused as already carried, with this "
        f"work order's id. To finish, carry only what did not move ({', '.join(unmoved)}); "
        f"that creates a second work order, so if one destination is wanted, add the "
        f"remainder to {new_wo_id} with `ds work-order add-task` instead."
    )


def carry_over(
    *,
    work_order_id: str,
    task_ids: list[str],
    reason: str,
    title: str,
    source_root: Path,
    dream_studio_home: Path | None = None,
) -> dict[str, Any]:
    """Move out-of-scope tasks to a new linked work order and record the split.

    Does NOT close the original -- close it afterwards, through the normal gates. Closing
    here would make carry-over a close path that skipped them, which is the thing being
    avoided.
    """
    from .start_shared import _require_db

    text = (reason or "").strip()
    if len(text) < _MIN_REASON:
        return {
            "ok": False,
            "error": (
                "A carry-over needs a reason a later reader can weigh: what changed about "
                "the scope, or how the work order was mis-scoped when authored. "
                "Carry-over is not for moving work you would rather do later — switch "
                "work orders instead (`ds work-order next`)."
            ),
        }
    if not task_ids:
        return {"ok": False, "error": "No tasks named to carry over."}
    # The same id named twice is one task, not two: carrying it twice in one call would
    # create it twice on the new work order.
    task_ids = list(dict.fromkeys(task_ids))

    db_path = _require_db(source_root, dream_studio_home)
    try:
        with _carry_lock(db_path):
            return _carry_locked(
                work_order_id=work_order_id,
                task_ids=task_ids,
                text=text,
                title=title,
                db_path=db_path,
                source_root=source_root,
                dream_studio_home=dream_studio_home,
            )
    except CarryBusy as exc:
        return {"ok": False, "error": str(exc)}


def _carry_locked(
    *,
    work_order_id: str,
    task_ids: list[str],
    text: str,
    title: str,
    db_path: Path,
    source_root: Path,
    dream_studio_home: Path | None,
) -> dict[str, Any]:
    """The carry itself, run with the carry lock held so its checks and writes are one unit."""
    from .artifacts import set_wo_artifact
    from .mutations import create_task, create_work_order

    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        wo = conn.execute(
            "SELECT project_id, milestone_id, work_order_type, title"
            " FROM business_work_orders WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        if wo is None:
            return {"ok": False, "error": f"Work order not found: {work_order_id}"}
        open_tasks = _open_tasks(conn, work_order_id)
        # A task carried out earlier reads 'deleted' and is no longer here, so it is not
        # something that "remains" -- counting it would let a second carry empty the
        # work order past the something-must-remain check.
        total = conn.execute(
            "SELECT COUNT(*) FROM business_tasks WHERE work_order_id = ? AND status != 'deleted'",
            (work_order_id,),
        ).fetchone()[0]
        status_of = {
            row["task_id"]: row["status"]
            for row in conn.execute(
                "SELECT task_id, status FROM business_tasks WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchall()
        }
    finally:
        conn.close()

    # A TASK LIVES ON ONE WORK ORDER. The carry record is the authority for "already
    # carried", not the task row: the row only reads 'deleted' once the projection has
    # applied the event, and a carry must not depend on that having happened. Without this
    # a second carry of the same task re-created it on yet another work order.
    already = carried_destinations(work_order_id, db_path=db_path)
    repeated = {t: already[t] for t in dict.fromkeys(task_ids) if t in already}
    if repeated:
        named = "; ".join(f"{t} -> {dest or 'another work order'}" for t, dest in repeated.items())
        return {
            "ok": False,
            "error": (
                f"Already carried out of this work order: {named}. A task lives on one "
                f"work order, so it cannot be carried a second time from here. If the "
                f"scope changed again, carry the copy from the work order it went to "
                f"(`ds work-order tasks <that work order>`)."
            ),
            "already_carried": repeated,
        }

    unknown = [t for t in task_ids if t not in open_tasks]
    if unknown:
        named = ", ".join(f"{t} ({status_of.get(t, 'not on this work order')})" for t in unknown)
        return {
            "ok": False,
            "error": (
                f"Not open tasks on this work order: {named}. "
                f"A task that is complete or cancelled cannot be carried; one that reads "
                f"'deleted' with no carry record was removed some other way, and "
                f"`ds work-order tasks {work_order_id}` shows what each one is."
            ),
        }

    # SOMETHING MUST REMAIN. A work order that carries everything away was not re-scoped,
    # it was abandoned, and closing it afterwards would assert work happened when none did.
    # Block it, and name the honest alternative rather than leaving the operator to find
    # --force.
    if len(task_ids) >= total:
        return {
            "ok": False,
            "error": (
                f"This would carry away all {total} task(s), leaving nothing to close at. "
                f"That is not a re-scope, it is an abandonment — and closing the original "
                f"afterwards would assert that work happened here when none did. "
                f"Re-title this work order instead, or block it with a reason "
                f"(`ds work-order block {work_order_id} --reason ...`)."
            ),
        }

    now = datetime.now(UTC).isoformat()
    created = create_work_order(
        project_id=wo["project_id"],
        milestone_id=wo["milestone_id"],
        title=title,
        description=(
            f"Carried out of work order {work_order_id} on {now[:10]} because the scope "
            f"changed.\n\nReason given: {text}\n\n"
            f"These tasks were authored on {wo['title']!r} and turned out to belong to "
            f"different work. The original was closed at its true scope; this work order "
            f"holds the remainder."
        ),
        work_order_type=wo["work_order_type"],
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    if not created.get("ok"):
        return created
    new_wo_id = created["work_order_id"]

    moved: list[dict[str, str]] = []
    unrecorded_deletions: list[str] = []

    # THE ORIGINAL ACCUMULATES. The artifact is an upsert, and the close gate exempts only
    # the tasks it names -- so a second carry that wrote only its own tasks would erase the
    # first carry's exemption and leave those tasks blocking the close again.
    prior = _carry_payload(work_order_id, db_path=db_path)
    earlier = [
        {"carried_to": prior.get("carried_to") or "", "reason": prior.get("reason"), **entry}
        for entry in prior.get("moved", [])
        if isinstance(entry, dict) and entry.get("from_task_id")
    ]

    def _record(entries: list[dict[str, Any]]) -> str:
        return json.dumps(
            {
                "reason": text,
                "carried_to": new_wo_id,
                "carried_from": work_order_id,
                "moved": entries,
                "recorded_at": now,
            },
            indent=2,
        )

    def _unmoved() -> list[str]:
        done = {entry["from_task_id"] for entry in moved}
        return [t for t in task_ids if t not in done]

    def _store_record() -> dict[str, Any] | None:
        """Write the record for everything moved so far; None when it landed on both sides.

        BOTH SIDES. The original needs it because the close gate reads it; the new work
        order needs it because a reader who lands there must be able to get back to where
        the work came from, and a one-way link is how provenance is lost.

        THE RECORD IS LOAD-BEARING, SO ITS FAILURE CANNOT BE SILENT. `_check_tasks_done`
        reads this artifact to exempt the carried tasks; without it the close gate refuses
        forever. And by this point the tasks are ALREADY moved -- task.deleted is emitted
        and the new work order exists -- so reporting ok:True on a failed write would leave
        the original permanently unclosable while telling the operator the carry succeeded.

        Measured 2026-09-02: set_wo_artifact returned False on a locked database and every
        caller here ignored it. That is how 154 review verdicts went to disk unnoticed.
        """
        try:
            stored_from = set_wo_artifact(
                work_order_id,
                CARRY_KIND,
                _record(earlier + moved),
                instance_key=CARRY_KEY,
                db_path=db_path,
            )
            stored_to = set_wo_artifact(
                new_wo_id, CARRY_KIND, _record(moved), instance_key=CARRY_KEY, db_path=db_path
            )
        except Exception as exc:  # noqa: BLE001 - surface it; never claim a carry that is half done
            return {
                "ok": False,
                "error": _recovery_advice(
                    work_order_id,
                    new_wo_id,
                    stored_from=False,
                    detail=f"the split could not be recorded ({type(exc).__name__}: {exc})",
                    unmoved=_unmoved(),
                ),
                "carried_to": new_wo_id,
                "moved": moved,
                "recoverable_by_rerun": False,
            }
        if not (stored_from and stored_to):
            return {
                "ok": False,
                # WHICH SIDE LANDED CHANGES THE ADVICE. This branch blamed "the artifact
                # table is absent" even when `stored_from` had SUCCEEDED -- in which case
                # the table demonstrably exists and the original IS closable, while the
                # operator was told the carry failed outright.
                "error": _recovery_advice(
                    work_order_id,
                    new_wo_id,
                    stored_from=bool(stored_from),
                    detail=(
                        "the record did not land on the new work order"
                        if stored_from
                        else "this authority's schema predates the artifact table"
                    ),
                    unmoved=_unmoved(),
                ),
                "carried_to": new_wo_id,
                "moved": moved,
                "recoverable_by_rerun": False,
            }
        return None

    for task_id in task_ids:
        row = open_tasks[task_id]
        try:
            made = create_task(
                work_order_id=new_wo_id,
                project_id=wo["project_id"],
                title=row["title"],
                description=row["description"] or "",
                acceptance_criteria=row["acceptance_criteria"],
                # A MOVE, NOT AN AUTHORING. This task is already in the authority; the
                # criterion floor in `create_task` would refuse the ones filed before
                # there was a floor, and refusing here deletes work rather than raising a
                # standard.
                carried_from=task_id,
                source_root=source_root,
                dream_studio_home=dream_studio_home,
            )
        except Exception as exc:  # noqa: BLE001 - a raise is a failed move like a refusal
            made = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if not made.get("ok"):
            return {
                "ok": False,
                "error": _partial_advice(
                    work_order_id, new_wo_id, task_id, made, moved, _unmoved()
                ),
                "partial_work_order": new_wo_id,
                "moved": moved,
                "unmoved": _unmoved(),
            }
        moved.append(
            {
                "from_task_id": task_id,
                "to_task_id": made["task_id"],
                "title": row["title"],
                "carried_to": new_wo_id,
                "reason": text,
            }
        )
        if not _emit_task_deleted(
            task_id=task_id,
            work_order_id=work_order_id,
            project_id=wo["project_id"],
            milestone_id=wo["milestone_id"],
            carried_to=new_wo_id,
        ):
            unrecorded_deletions.append(task_id)
        # RECORDED AS IT GOES, NOT AT THE END. The task is gone from the source the moment
        # its task.deleted event lands, so the record that exempts it must land with it.
        # Written once after the loop, a failure on the third task left the first two
        # deleted from the source, present on the new work order, and recorded nowhere:
        # the close gate then refused them forever and a retry was told the task was
        # "completed", which is untrue.
        failure = _store_record()
        if failure is not None:
            return failure

    result: dict[str, Any] = {
        "ok": True,
        "work_order_id": work_order_id,
        "carried_to": new_wo_id,
        "moved": moved,
        "remaining_tasks": total - len(task_ids),
        "next_command": f"ds work-order close {work_order_id}",
    }
    if unrecorded_deletions:
        # The carry itself is complete and recorded, and the close gate reads the artifact,
        # so this stays ok:True. Reporting ok:False would invite a re-run, which re-creates
        # the tasks on a second work order. But the move was NOT written to the event stream
        # for these tasks, so a projection rebuild will show them open on the original.
        result["warnings"] = [
            f"task.deleted could not be recorded for {len(unrecorded_deletions)} moved task(s)"
            f" ({', '.join(unrecorded_deletions)}); the carry record on the work order still"
            " exempts them at close, but their rows on the original will look open until the"
            " event is written. Do not re-run the carry: it would duplicate them."
        ]
        result["unrecorded_deletions"] = unrecorded_deletions
    return result


def _emit_task_deleted(
    *,
    task_id: str,
    work_order_id: str,
    project_id: str,
    milestone_id: str | None,
    carried_to: str,
) -> bool:
    """Remove the task from THIS work order in the projection. True when the event was written.

    business_tasks is a projection, so a direct UPDATE would be erased on the next
    rebuild. The event carries the destination in its payload, which makes the move
    reconstructible from the event stream alone rather than only from the artifact.

    THE TIMESTAMP IS TAKEN HERE, NOT BY THE CALLER. The projection reads events strictly
    after its cursor's timestamp, and creating the new work order and its tasks (each of
    which ticks the projection) happens after the caller's ``now``. An event stamped with
    that earlier ``now`` landed behind the cursor and was never projected, so the carried
    task kept reading 'pending' on the source work order -- which is what let the same
    task be carried again. Measured on a live authority 2026-12-29: carried tasks from
    October and December still 'pending' on their source.
    """
    now = datetime.now(UTC).isoformat()
    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        _spool_writer.write_event(
            CanonicalEventEnvelope(
                event_type="task.deleted",
                session_id=None,
                payload={
                    "deletion_context": "carried_to_another_work_order",
                    "carried_to": carried_to,
                },
                timestamp=now,
                severity="info",
                trace={
                    "domain": "sdlc",
                    "project_id": project_id,
                    "milestone_id": milestone_id,
                    "work_order_id": work_order_id,
                    "task_id": task_id,
                    "attribution_status": "fully_attributed",
                },
            ).to_dict()
        )
        from core.projections.runner import sync_tick as _sync_tick

        _sync_tick()
        return True
    except Exception:
        # The artifact is the gate's source of truth, so a failed emit degrades to a
        # stale-looking task row rather than a wrong close decision -- but the caller is
        # told, because a move the event stream never saw cannot be rebuilt.
        return False
