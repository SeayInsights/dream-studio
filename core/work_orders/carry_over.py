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


def _record_failure_advice(
    work_order_id: str,
    new_wo_id: str,
    task_id: str,
    *,
    source_cause: str | None,
    destination_cause: str | None,
    unmoved: list[str],
) -> str:
    """What is true after the carry record could not be written, and the command that fixes it.

    A cause is None when that side's record landed. The task is NOT deleted from the source
    until both records have landed, so in every state below it still reads open on
    ``work_order_id`` and its copy is on ``new_wo_id``.

    THE OLD ADVICE COULD NOT WORK, TWICE. It once said "re-run; it is idempotent", which it
    was not. Its replacement said to re-run and pass the same task ids once the source's record
    had landed, and that re-run is refused as already carried; for the other half-recorded
    state it blamed the schema although the record on the new work order had landed. Each
    state now names its own cause and the one command that repairs it.
    """
    close = (
        f"The close gate reads the carry-over record on {work_order_id} to exempt carried "
        f"tasks, so {work_order_id} will refuse to close until that record exists."
    )
    tail = ""
    if unmoved:
        tail = (
            f" The carry stopped there: {', '.join(unmoved)} were NOT moved and are still open "
            f"on {work_order_id}; carry them once this is repaired."
        )
    if source_cause and destination_cause:
        both_refused = (
            " This authority's schema predates the artifact table."
            if "returned False" in source_cause and "returned False" in destination_cause
            else ""
        )
        return (
            f"The task {task_id} was copied to {new_wo_id} but the split could not be recorded "
            f"on either work order: {work_order_id}: {source_cause}; {new_wo_id}: "
            f"{destination_cause}.{both_refused} Nothing was recorded and the task still reads "
            f"open on {work_order_id}. {close} Once the authority accepts writes, re-run this "
            f"carry-over naming {task_id}"
            + (f" and {', '.join(unmoved)}" if unmoved else "")
            + f": the copy already on {new_wo_id} is recognised and adopted, so it is not "
            "copied again."
        )
    if destination_cause:
        return (
            f"The task {task_id} was copied to {new_wo_id} and the carry-over record DID land on "
            f"{work_order_id}, so its close is not blocked -- what is missing is the back-link "
            f"on {new_wo_id} ({destination_cause}), which leaves that work order without "
            f"provenance. The task still reads open on {work_order_id}. Repair it with "
            f"`ds work-order carry-repair --apply`, which writes the back-link and marks the "
            f"task moved; naming the task in another carry-over is refused as already "
            f"carried.{tail}"
        )
    return (
        f"The task {task_id} was copied to {new_wo_id} and the record DID land there, but the "
        f"record on {work_order_id} did not ({source_cause}). The task still reads open on "
        f"{work_order_id}. {close} Repair it with "
        f"`ds work-order carry-repair --apply --include-unrecorded`, which writes the record "
        f"from the one on {new_wo_id} and marks the task moved; naming the task in another "
        f"carry-over is refused as already carried.{tail}"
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


def _carried_description_prefix(work_order_id: str) -> str:
    """How the description of every work order a carry creates begins.

    It is the only mark a destination carries before any record names it, so the carry that
    writes it and the retry that looks for an interrupted carry's work order share this one
    definition.
    """
    return f"Carried out of work order {work_order_id} on "


def _recorded_destinations(work_order_id: str, *, db_path: Path) -> dict[str, str]:
    """Task id -> destination, from this work order's record AND any other record naming its tasks.

    A record on the destination alone (the source's write failed or was overwritten) still means
    the task was copied; a carry that read only the source's record copied it again. A task is
    matched by its own id, not by a record's ``carried_from``: a work order that was carried TO
    and then carried FROM keeps both kinds of entry in its one record.
    """
    found = dict(carried_destinations(work_order_id, db_path=db_path))
    conn = sqlite3.connect(str(db_path))
    try:
        own = {
            row[0]
            for row in conn.execute(
                "SELECT task_id FROM business_tasks WHERE work_order_id = ?", (work_order_id,)
            )
        }
        for stored_on, payload in _carry_records(conn):
            for entry in payload.get("moved", []):
                if isinstance(entry, dict) and entry.get("from_task_id") in own:
                    found.setdefault(entry["from_task_id"], entry.get("carried_to") or stored_on)
    finally:
        conn.close()
    return found


def _orphan_copies(
    work_order_id: str, tasks: dict[str, sqlite3.Row], *, db_path: Path
) -> dict[str, tuple[str, str]]:
    """Copies an interrupted carry made and never recorded: task id -> (copy's id, its work order).

    A process killed after ``create_task`` and before the record leaves the task on the
    destination and open on the source with nothing naming either; the retry then made a third
    copy. The copy is recognised by where it is (a work order whose description says it was
    carried out of this one), what it is (the same title, description and criterion), and that no
    carry record names it as the copy of anything.
    """
    try:
        # A copy whose event reached the spool but was never projected is not a row yet.
        from core.projections.runner import sync_tick

        sync_tick()
    except Exception:  # noqa: BLE001 - the scan degrades to what is projected
        pass
    prefix = _carried_description_prefix(work_order_id)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        named = {
            entry["to_task_id"]
            for _, payload in _carry_records(conn)
            for entry in payload.get("moved", [])
            if isinstance(entry, dict) and entry.get("to_task_id")
        }
        free = [
            row
            for row in conn.execute(
                "SELECT t.task_id, t.work_order_id, t.title, t.description,"
                " t.acceptance_criteria FROM business_tasks t"
                " JOIN business_work_orders w ON w.work_order_id = t.work_order_id"
                " WHERE substr(w.description, 1, ?) = ?"
                "   AND t.status NOT IN ('deleted', 'cancelled')"
                " ORDER BY t.created_at, t.task_id",
                (len(prefix), prefix),
            ).fetchall()
            if row["task_id"] not in named
        ]
    finally:
        conn.close()

    def _same(copy: sqlite3.Row, original: sqlite3.Row) -> bool:
        return all(
            (copy[column] or "") == (original[column] or "")
            for column in ("title", "description", "acceptance_criteria")
        )

    found: dict[str, tuple[str, str]] = {}
    for task_id, original in tasks.items():
        match = next((copy for copy in free if _same(copy, original)), None)
        if match is not None:
            found[task_id] = (match["task_id"], match["work_order_id"])
            free.remove(match)
    return found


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
    #
    # THE DESTINATION'S RECORD COUNTS TOO. A carry whose write to the source failed leaves the
    # task named by the destination's record alone; reading only the source's record let a
    # retry copy it again.
    already = _recorded_destinations(work_order_id, db_path=db_path)
    repeated = {t: already[t] for t in dict.fromkeys(task_ids) if t in already}
    if repeated:
        named = "; ".join(f"{t} -> {dest or 'another work order'}" for t, dest in repeated.items())
        # A repeat is usually a finished carry. When it is not, the operator is told what
        # `carry-repair` will really do with each task, asked of the same function its dry run
        # asks: a command is named only for a task it will finish, and for one it will skip the
        # text says why and what is left to do.
        finish = ""
        unfinished = {
            i["task_id"]: i for i in find_stuck_carries(db_path=db_path) if i["task_id"] in repeated
        }
        fixable = [t for t, i in unfinished.items() if _why_not_repairable(i, True) is None]
        if fixable:
            flag = (
                " --include-unrecorded"
                if any(unfinished[t]["basis"] == "destination_record" for t in fixable)
                else ""
            )
            finish += (
                f" {', '.join(fixable)} still reads open here or has no record here, so the "
                f"carry is unfinished: `ds work-order carry-repair --apply{flag}` finishes it."
            )
        for task, item in unfinished.items():
            if task in fixable:
                continue
            # ONLY WHAT CLEARS THE REPORT IS NAMED. Re-creating the task on the destination does
            # not: the record still points at the copy that was deleted, so the task would stay
            # reported for ever. Completing the row here is what makes it stop being reported.
            if item["status"] != "deleted":
                remedy = (
                    f"the row here is the only copy left, so finish the work on it here and mark "
                    f"it done with `ds work-order task-done {item['work_order_id']} {task}`; "
                    f"carry-repair stops reporting it once it is complete"
                )
            else:
                remedy = (
                    "nothing recovers it, because the row here is deleted and the copy is gone; "
                    "it stays listed as a record of the loss, and if the work is still wanted "
                    "it has to be filed again as a new task"
                )
            finish += (
                f" {task} is unfinished and carry-repair will not touch it "
                f"({_why_not_repairable(item, True)}); {remedy}."
            )
        return {
            "ok": False,
            "error": (
                f"Already carried out of this work order: {named}. A task lives on one "
                f"work order, so it cannot be carried a second time from here. If the "
                f"scope changed again, carry the copy from the work order it went to "
                f"(`ds work-order tasks <that work order>`).{finish}"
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

    # A RETRY RESUMES AN INTERRUPTED CARRY. A process killed between `create_task` and the record
    # leaves the copy on a work order of its own with nothing naming it; creating the tasks again
    # made a third copy. The copies found are adopted, and their work order is the destination
    # (no second work order is made for the same carry).
    orphans = _orphan_copies(work_order_id, {t: open_tasks[t] for t in task_ids}, db_path=db_path)
    if orphans:
        holders = [holder for _, holder in orphans.values()]
        new_wo_id = max(dict.fromkeys(sorted(holders)), key=holders.count)
    else:
        created = create_work_order(
            project_id=wo["project_id"],
            milestone_id=wo["milestone_id"],
            title=title,
            description=(
                f"{_carried_description_prefix(work_order_id)}{now[:10]} because the scope "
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
    adopted: list[str] = []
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

    def _record(entries: list[dict[str, Any]], carried_to: str) -> str:
        return json.dumps(
            {
                "reason": text,
                "carried_to": carried_to,
                "carried_from": work_order_id,
                "moved": entries,
                "recorded_at": now,
            },
            indent=2,
        )

    def _unmoved() -> list[str]:
        done = {entry["from_task_id"] for entry in moved}
        return [t for t in task_ids if t not in done]

    def _destination_entries(destination: str) -> list[dict[str, Any]]:
        """What the record on `destination` names: what it already did, plus what moved to it."""
        moved_ids = {entry["from_task_id"] for entry in moved}
        kept = [
            entry
            for entry in _carry_payload(destination, db_path=db_path).get("moved", [])
            if isinstance(entry, dict) and entry.get("from_task_id") not in moved_ids
        ]
        return kept + [entry for entry in moved if entry["carried_to"] == destination]

    def _write(work_order: str, entries: list[dict[str, Any]], carried_to: str) -> str | None:
        """Write one side's record. None when it landed, else what went wrong."""
        try:
            stored = set_wo_artifact(
                work_order,
                CARRY_KIND,
                _record(entries, carried_to),
                instance_key=CARRY_KEY,
                db_path=db_path,
            )
        except Exception as exc:  # noqa: BLE001 - surface it; never claim a carry that is half done
            return f"{type(exc).__name__}: {exc}"
        return None if stored else "the write returned False"

    def _store_record() -> dict[str, Any] | None:
        """Write the record for everything moved so far; None when it landed on both sides.

        BOTH SIDES, AND BOTH ARE ATTEMPTED. The original needs the record because the close
        gate reads it; the new work order needs it because a reader who lands there must be
        able to get back to where the work came from, and a one-way link is how provenance is
        lost. One side failing does not stop the other from being tried: which side landed
        decides the repair, and `carry-repair` completes either from the other.

        THE RECORD IS LOAD-BEARING, SO ITS FAILURE CANNOT BE SILENT. `_check_tasks_done`
        reads this artifact to exempt the carried tasks; without it the close gate refuses
        forever, so reporting ok:True on a failed write would leave the original unclosable
        while telling the operator the carry succeeded.

        THE ROW IS NOT DELETED UNTIL THIS RETURNS None. The record used to be written after
        the task.deleted event, so a failed or killed write left a task deleted from the
        source and named nowhere, which no command could find. Now a failed write leaves the
        task open on the source with its copy on the destination, which `carry-repair` finds.

        Measured 2026-09-02: set_wo_artifact returned False on a locked database and every
        caller here ignored it. That is how 154 review verdicts went to disk unnoticed.
        """
        last = moved[-1]
        destination = last["carried_to"]
        source_cause = _write(work_order_id, earlier + moved, new_wo_id)
        destination_cause = _write(destination, _destination_entries(destination), destination)
        if source_cause is None and destination_cause is None:
            return None
        return {
            "ok": False,
            "error": _record_failure_advice(
                work_order_id,
                destination,
                last["from_task_id"],
                source_cause=source_cause,
                destination_cause=destination_cause,
                unmoved=_unmoved(),
            ),
            "carried_to": destination,
            "moved": moved,
            "unmoved": _unmoved(),
            "recoverable_by_rerun": source_cause is not None and destination_cause is not None,
        }

    for task_id in task_ids:
        row = open_tasks[task_id]
        if task_id in orphans:
            copy_id, destination = orphans[task_id]
            adopted.append(task_id)
        else:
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
            copy_id, destination = made["task_id"], new_wo_id
        moved.append(
            {
                "from_task_id": task_id,
                "to_task_id": copy_id,
                "title": row["title"],
                "carried_to": destination,
                "reason": text,
            }
        )
        # RECORDED AS IT GOES, AND BEFORE THE TASK LEAVES THE SOURCE. The record that exempts a
        # task must land first, and with it for each task rather than once after the loop: a
        # failure on the third task left the first two deleted from the source, present on the
        # new work order, and recorded nowhere, so the close gate refused them forever.
        failure = _store_record()
        if failure is not None:
            return failure
        if not _emit_task_deleted(
            task_id=task_id,
            work_order_id=work_order_id,
            project_id=wo["project_id"],
            milestone_id=wo["milestone_id"],
            carried_to=destination,
        ):
            unrecorded_deletions.append(task_id)

    result: dict[str, Any] = {
        "ok": True,
        "work_order_id": work_order_id,
        "carried_to": new_wo_id,
        "moved": moved,
        "remaining_tasks": total - len(task_ids),
        "next_command": f"ds work-order close {work_order_id}",
    }
    if adopted:
        result["adopted"] = adopted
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


# -- Carries made before the projection fix: find the rows still reading open, and repair them --


def _carry_records(conn: sqlite3.Connection) -> list[tuple[str, dict[str, Any]]]:
    """Every carry record in the authority, as (work order it is stored on, parsed payload)."""
    from .artifact_envelope import unwrap

    try:
        rows = conn.execute(
            "SELECT work_order_id, content FROM business_work_order_artifacts"
            " WHERE kind = ? AND instance_key = ?",
            (CARRY_KIND, CARRY_KEY),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    records: list[tuple[str, dict[str, Any]]] = []
    for stored_on, content in rows:
        try:
            payload = json.loads(unwrap(content)[0] or "")
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            records.append((stored_on, payload))
    return records


def find_stuck_carries(*, db_path: Path, project_id: str | None = None) -> list[dict[str, Any]]:
    """Carried tasks `carry-repair` can finish, and ones it cannot.

    Read-only. A carry is finished when its task is marked moved on the source AND both work
    orders' records name it. Three things leave one unfinished, and each is reported:

    - the task still reads open on the source (before DEF-1 the ``task.deleted`` event was
      stamped behind the projection's cursor and never applied; since DEF-20 a carry whose record
      write failed stops before marking the task moved);
    - the source's record does not name it (``basis`` is ``destination_record``);
    - the destination's record does not name it (``destination_linked`` is False).

    A row already marked moved is reported only for the last two.

    A LINK IS FOUND BY THE CARRIED TASK'S ID, NOT BY WHICH RECORD IT SITS IN. Each work order has
    one record, and a work order that was carried to (D, from A) and then carried from (D to E)
    holds entries of both kinds in it, with a ``carried_from`` that can only name one of them.
    Reading ``carried_from`` made D's record look as though A's back-link on D was missing, and
    ``carry-repair`` never converged on a chain. The source is the work order the task's own row
    is on; the destination is the entry's ``carried_to``; a side is linked when a record stored on
    that work order names the task.

    TWO SOURCES, ONE ANSWER. A task is found when it is named by

    - ``recorded``: the source work order's own carry record; or
    - ``destination_record``: only some other record, never the source's. Before the record
      accumulated, a second carry from the same source overwrote the source's record, so the
      first carry's tasks fell out of it, and a failed write to the source leaves the task named
      by its destination alone.

    ``destination_copy_present`` says whether the copy on the destination is there (or, when it was
    carried on, wherever it went); repairing a row whose copy is gone would delete the only one.
    """
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    conn.row_factory = sqlite3.Row
    try:
        links: dict[str, dict[str, Any]] = {}
        for stored_on, payload in _carry_records(conn):
            for entry in payload.get("moved", []):
                if not isinstance(entry, dict) or not entry.get("from_task_id"):
                    continue
                destination = entry.get("carried_to") or payload.get("carried_to")
                if not destination and payload.get("carried_from") not in (None, stored_on):
                    destination = stored_on
                link = links.setdefault(
                    entry["from_task_id"],
                    {
                        "to_task_id": None,
                        "carried_to": None,
                        "title": None,
                        "reason": None,
                        "named_on": set(),
                    },
                )
                link["named_on"].add(stored_on)
                for key, value in (
                    ("to_task_id", entry.get("to_task_id")),
                    ("carried_to", destination),
                    ("title", entry.get("title")),
                    ("reason", entry.get("reason")),
                ):
                    link[key] = link[key] or value

        def _alive(task_id: str | None, work_order: str | None, seen: tuple[str, ...] = ()) -> bool:
            """Is the copy there, following it onward when it was itself carried?

            In a chain the copy on D of a task carried A->D reads 'deleted' once D carries it on
            to E; it is not gone, the work continues on E. A copy whose onward link is not
            recorded, or whose onward copy is gone, is gone.
            """
            if not task_id or not work_order:
                return False
            row = conn.execute(
                "SELECT status FROM business_tasks WHERE task_id = ? AND work_order_id = ?",
                (task_id, work_order),
            ).fetchone()
            if row is None:
                return False
            if row["status"] != "deleted":
                return True
            onward = links.get(task_id)
            if onward is None or task_id in seen:
                return False
            return _alive(onward["to_task_id"], onward["carried_to"], seen + (task_id,))

        stuck: list[dict[str, Any]] = []
        for task_id, link in links.items():
            row = conn.execute(
                "SELECT t.status, t.work_order_id, w.project_id FROM business_tasks t"
                " JOIN business_work_orders w ON w.work_order_id = t.work_order_id"
                " WHERE t.task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None or row["status"] in ("complete", "cancelled"):
                continue
            source = row["work_order_id"]
            item = {
                "work_order_id": source,
                "task_id": task_id,
                "to_task_id": link["to_task_id"],
                "carried_to": link["carried_to"],
                "title": link["title"],
                "reason": link["reason"],
                "basis": "recorded" if source in link["named_on"] else "destination_record",
                "destination_linked": link["carried_to"] in link["named_on"],
            }
            if row["status"] == "deleted" and (
                item["basis"] == "recorded" and item["destination_linked"]
            ):
                continue  # moved, and recorded on both sides: finished
            if project_id and row["project_id"] != project_id:
                continue
            stuck.append(
                {
                    **item,
                    "status": row["status"],
                    "destination_copy_present": _alive(item["to_task_id"], item["carried_to"]),
                }
            )
        return sorted(stuck, key=lambda i: (i["work_order_id"], i["task_id"]))
    finally:
        conn.close()


def _why_not_repairable(item: dict[str, Any], include_destination_record: bool) -> str | None:
    """Why `carry-repair` will not touch this item, or None when it will."""
    if not item["destination_copy_present"]:
        if item["status"] == "deleted":
            return (
                "the row here is already deleted and the copy on the destination is not there, "
                "so there is nothing left to link"
            )
        return "the copy on the destination is not there, so removing this row would lose the task"
    if item["basis"] == "destination_record" and not include_destination_record:
        return (
            "only the destination's record names it; pass --include-unrecorded to "
            "record it on the source and repair it"
        )
    return None


def _merge_entry(
    work_order_id: str, item: dict[str, Any], *, carried_to: str, db_path: Path
) -> str | None:
    """Add the carried task to the record on `work_order_id`. None when it landed, else why."""
    from .artifacts import set_wo_artifact

    prior = _carry_payload(work_order_id, db_path=db_path)
    entries = [
        e
        for e in prior.get("moved", [])
        if isinstance(e, dict) and e.get("from_task_id") != item["task_id"]
    ]
    entries.append(
        {
            "from_task_id": item["task_id"],
            "to_task_id": item["to_task_id"],
            "title": item["title"],
            "carried_to": item["carried_to"],
            "reason": item.get("reason") or "recorded by carry repair from the other side's record",
        }
    )
    try:
        stored = set_wo_artifact(
            work_order_id,
            CARRY_KIND,
            json.dumps(
                {
                    "reason": prior.get("reason") or "recovered by carry repair",
                    "carried_to": prior.get("carried_to") or carried_to,
                    "carried_from": item["work_order_id"],
                    "moved": entries,
                    "recorded_at": prior.get("recorded_at") or datetime.now(UTC).isoformat(),
                },
                indent=2,
            ),
            instance_key=CARRY_KEY,
            db_path=db_path,
        )
    except Exception as exc:  # noqa: BLE001 - reported as a failed repair, not raised
        return f"{type(exc).__name__}: {exc}"
    return None if stored else "the write returned False"


def repair_stuck_carries(
    *,
    source_root: Path,
    dream_studio_home: Path | None = None,
    project_id: str | None = None,
    include_destination_record: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    """Finish the carries `find_stuck_carries` reports, through the event stream.

    Dry run unless ``apply``. A repair makes both records name the task, then (when the row
    still reads open) writes the same ``task.deleted`` event a carry writes, so it survives a
    projection rebuild; it never edits a row, and it never creates a task. It is idempotent: a
    repaired task is no longer reported.

    ``destination_record`` tasks are repaired only with ``include_destination_record``,
    because the source's record does not name them: repairing one first adds it to the
    source's record (the close gate exempts only what that record names). A task whose
    destination copy is not present is never touched.

    The whole of it runs under the carry lock, so it cannot interleave with a carry.
    """
    from .start_shared import _require_db

    db_path = _require_db(source_root, dream_studio_home)
    try:
        with _carry_lock(db_path):
            stuck = find_stuck_carries(db_path=db_path, project_id=project_id)
            repaired: list[dict[str, Any]] = []
            skipped: list[dict[str, Any]] = []
            failed: list[dict[str, Any]] = []
            for item in stuck:
                reason = _why_not_repairable(item, include_destination_record)
                if reason:
                    skipped.append({**item, "reason": reason})
                    continue
                if not apply:
                    repaired.append(item)
                    continue
                conn = sqlite3.connect(str(db_path))
                conn.row_factory = sqlite3.Row
                try:
                    wo = conn.execute(
                        "SELECT project_id, milestone_id FROM business_work_orders"
                        " WHERE work_order_id = ?",
                        (item["work_order_id"],),
                    ).fetchone()
                finally:
                    conn.close()
                problem = None
                if item["basis"] == "destination_record":
                    problem = _merge_entry(
                        item["work_order_id"],
                        item,
                        carried_to=item["carried_to"],
                        db_path=db_path,
                    )
                    if problem:
                        problem = f"the source's record could not be written ({problem})"
                if problem is None and not item["destination_linked"]:
                    problem = _merge_entry(
                        item["carried_to"], item, carried_to=item["carried_to"], db_path=db_path
                    )
                    if problem:
                        problem = f"the destination's record could not be written ({problem})"
                if problem:
                    failed.append({**item, "reason": problem})
                    continue
                if item["status"] != "deleted" and not _emit_task_deleted(
                    task_id=item["task_id"],
                    work_order_id=item["work_order_id"],
                    project_id=wo["project_id"],
                    milestone_id=wo["milestone_id"],
                    carried_to=item["carried_to"],
                ):
                    failed.append({**item, "reason": "task.deleted could not be written"})
                    continue
                repaired.append(item)
            remaining = find_stuck_carries(db_path=db_path, project_id=project_id) if apply else []
    except CarryBusy as exc:
        return {"ok": False, "error": str(exc)}
    still = {i["task_id"] for i in remaining}
    if apply:
        failed += [
            {**i, "reason": "still reported after the repair"}
            for i in repaired
            if i["task_id"] in still
        ]
        repaired = [i for i in repaired if i["task_id"] not in still]
    return {
        "ok": not failed,
        "applied": apply,
        "found": len(stuck),
        "repaired" if apply else "would_repair": repaired,
        "skipped": skipped,
        "failed": failed,
    }
