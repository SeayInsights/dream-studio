"""Work Order model constants."""

from __future__ import annotations

#: What to pick up first. ORDERED, most urgent to least -- the tuple order IS the queue
#: order, which is why this is a tuple and not a set.
#:
#: Three agents write to this queue: review before a push, the watcher after
#: one, and the session doing the building. A level each of them can choose freely would
#: be `blocker` within a week, so the level is DERIVED where it can be -- the watcher
#: always writes `blocker` because a red main is a fact rather than a judgment, and a lane
#: takes its level from its own recorded precedent. `normal` is the default so that
#: creating a work order never requires classifying it.
#:
#: Mirrored by a CHECK constraint in migration 157: a priority the platform does not
#: declare is refused at the write, not stored and sorted somewhere arbitrary.
WORK_ORDER_PRIORITIES: tuple[str, ...] = ("blocker", "defect", "normal", "backlog")

#: The default, named once so the CLI, the schema and the queue cannot disagree.
DEFAULT_WORK_ORDER_PRIORITY = "normal"

#: The declared work-order types live in `core.work_orders.type_registry`, not here.
#: This was a closed tuple, `WORK_ORDER_TYPES`, with four private subsets in four other
#: modules; the registry holds each type's artifact class and its UI-bearing, brief-
#: staling and verification-exempt facts, so a type is declared once and a pack can add
#: one. Read it with `work_order_type_names()`; a snapshot constant would go stale the
#: moment a type was registered.

# business_work_orders lifecycle terminal statuses. A WO in one of these states is retired,
# not outstanding, so it must never count as a blocker in a precondition/completeness check. This is
# the single source of truth for every such check — start (blocking_milestone_count),
# sequence predecessors, WO-close milestone-complete signal, and milestone close.
# It exists because ac6d3a53 fixed only milestone close and left the other three
# sites reading `NOT IN ('closed', 'cancelled')` (missing 'deleted'), which blocked
# an entire milestone. Add a new terminal status here once; every check inherits it.
TERMINAL_WO_STATUSES: tuple[str, ...] = ("closed", "cancelled", "deleted")


def terminal_wo_status_placeholders() -> str:
    """SQL placeholder list matching TERMINAL_WO_STATUSES, e.g. ``'?,?,?'``.

    Pair the returned fragment with ``*TERMINAL_WO_STATUSES`` in the params so a
    ``status NOT IN (...)`` clause stays bound to the single terminal-status set.
    """
    return ",".join("?" * len(TERMINAL_WO_STATUSES))
