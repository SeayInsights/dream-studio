"""Work order projection — derives business_work_orders from business_canonical_events.

This is the first v2-compliant projection and serves as the template for all
future projections.  It replays the work order lifecycle: created → in_progress →
in_review → pushed → [ci_issues] → closed, with blocked reachable from any open phase
and unblock returning to it (core.work_orders.task_status.WORK_ORDER_TRANSITIONS).

Phase 18.1.5 — ProjectionEngine reads from business_canonical_events; this
class contains only the state-machine logic, not any engine plumbing.
"""

import logging
import sqlite3
from datetime import datetime, UTC
from typing import Any

from core.projections.framework import Projection, RetryPolicy
from core.work_orders.models import DEFAULT_WORK_ORDER_PRIORITY, WORK_ORDER_PRIORITIES
from core.work_orders.task_status import (
    BLOCKABLE_WORK_ORDER_STATUSES,
    creation_status,
    remembers_block_phase,
    status_for,
)

logger = logging.getLogger(__name__)

_TABLE = "business_work_orders"


def _open_phase(value: object) -> str | None:
    """A phase a work order can be blocked from, or None. Never a value the column refuses."""
    text = str(value).strip() if value is not None else ""
    return text if text in BLOCKABLE_WORK_ORDER_STATUSES else None


def _coerce_priority(value: object) -> str:
    """A declared priority, or the default. Never a value the column would refuse."""
    text = str(value).strip() if value is not None else ""
    return text if text in WORK_ORDER_PRIORITIES else DEFAULT_WORK_ORDER_PRIORITY


class WorkOrderProjection(Projection):
    """Materializes business_work_orders from business_canonical_events.

    Handles the full work order lifecycle:
      work_order.created   → INSERT row with status='created'
      work_order.started   → status='in_progress', set started_at
      work_order.blocked   → status='blocked', set blocked_at + block_reason
      work_order.unblocked → status=the phase it was blocked from (payload to_status, else the recorded blocked_from_status, else 'in_progress'), clear block_reason
      work_order.closed    → status='closed', set closed_at

    Out-of-order tolerance:
      Any event arriving before its work_order.created event is handled by
      inserting a skeleton row first so the update is never silently dropped.
    """

    name = "work_order_projection"
    consumed_event_types = [
        "work_order.created",
        "work_order.started",
        "work_order.review_requested",
        "work_order.pushed",
        "work_order.ci_failed",
        "work_order.blocked",
        "work_order.unblocked",
        "work_order.reopened",
        "work_order.closed",
        "work_order.cancelled",
        "work_order.deleted",
        "work_order.reordered",
        "work_order.dependency_added",
        "work_order.dependency_removed",
    ]
    source_canonical = "business"
    target_tables = ["work_order_dependencies", _TABLE]
    retry_policy = RetryPolicy(max_retries=3, base_delay_seconds=1.0)

    def setup_tables(self, conn: sqlite3.Connection) -> None:
        # Migration 069 owns the business_work_orders DDL.
        pass

    def handle(self, event: dict[str, Any], conn: sqlite3.Connection) -> int:
        """Apply one canonical event to business_work_orders.

        Returns 1 for every successfully applied event, 0 if skipped (idempotent
        duplicate or unresolvable payload).
        """
        # Idempotency: skip events we have already applied to this table.
        if self.is_already_processed(event["event_id"], _TABLE, conn):
            return 0

        payload = event.get("payload") or {}
        event_type = event["event_type"]
        event_id = event["event_id"]
        ts = event["event_timestamp"]
        now = datetime.now(UTC).isoformat()

        # work_order_id is denormalized onto the canonical row; fall back to
        # the payload for events emitted before the denormalization was added.
        work_order_id = event.get("work_order_id") or payload.get("work_order_id")
        if not work_order_id:
            logger.warning(
                "WorkOrderProjection: event %s (%s) has no work_order_id — skipping",
                event_id,
                event_type,
            )
            return 0

        project_id = event.get("project_id") or payload.get("project_id")
        milestone_id = event.get("milestone_id") or payload.get("milestone_id")

        if event_type == "work_order.created":
            return self._handle_created(
                conn, work_order_id, project_id, milestone_id, payload, event_id, ts, now
            )
        # For every non-created event, ensure the row exists first.
        # A closed or blocked event can legitimately arrive before created
        # when events are ingested out of chronological order.
        self._ensure_skeleton(conn, work_order_id, project_id, now)

        if event_type == "work_order.started":
            return self._handle_started(conn, work_order_id, event_id, ts, now)
        if event_type in (
            "work_order.review_requested",
            "work_order.pushed",
            "work_order.ci_failed",
        ):
            return self._handle_status_only(conn, work_order_id, event_type, event_id, now)
        if event_type == "work_order.blocked":
            return self._handle_blocked(conn, work_order_id, payload, event_id, ts, now)
        if event_type == "work_order.unblocked":
            return self._handle_unblocked(conn, work_order_id, payload, event_id, ts, now)
        if event_type == "work_order.reopened":
            return self._handle_reopened(conn, work_order_id, event_id, ts, now)
        if event_type == "work_order.closed":
            return self._handle_closed(conn, work_order_id, event_id, ts, now)
        if event_type == "work_order.cancelled":
            return self._handle_cancelled(conn, work_order_id, event_id, ts, now)
        if event_type == "work_order.deleted":
            return self._handle_deleted(conn, work_order_id, event_id, now)
        if event_type == "work_order.reordered":
            order = payload.get("sequence_order")
            if not isinstance(order, int) or isinstance(order, bool):
                logger.warning("WorkOrderProjection: invalid sequence_order in %s", event_id)
                return 0
            conn.execute(
                f"UPDATE {_TABLE} SET sequence_order = ?, last_event_id = ?,"
                " last_updated_at = ? WHERE work_order_id = ?",
                (order, event_id, ts, work_order_id),
            )
            return 1
        if event_type in ("work_order.dependency_added", "work_order.dependency_removed"):
            depends_on_id = payload.get("depends_on_id")
            if not isinstance(depends_on_id, str) or not depends_on_id:
                logger.warning("WorkOrderProjection: missing depends_on_id in %s", event_id)
                return 0
            if event_type == "work_order.dependency_added":
                self._ensure_skeleton(conn, depends_on_id, project_id, now)
                conn.execute(
                    "INSERT OR IGNORE INTO work_order_dependencies"
                    " (work_order_id, depends_on_id, created_at) VALUES (?, ?, ?)",
                    (work_order_id, depends_on_id, ts),
                )
            else:
                conn.execute(
                    "DELETE FROM work_order_dependencies"
                    " WHERE work_order_id = ? AND depends_on_id = ?",
                    (work_order_id, depends_on_id),
                )
            conn.execute(
                f"UPDATE {_TABLE} SET last_event_id = ?, last_updated_at = ?"
                " WHERE work_order_id = ?",
                (event_id, ts, work_order_id),
            )
            return 1

        # Declared in consumed_event_types but not handled — defensive fallback.
        logger.warning(
            "WorkOrderProjection: unhandled event_type '%s' for %s", event_type, work_order_id
        )
        return 0

    # ── Event handlers ────────────────────────────────────────────────────────

    def _handle_created(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        project_id: str | None,
        milestone_id: str | None,
        payload: dict,
        event_id: str,
        ts: str,
        now: str,
    ) -> int:
        """INSERT OR IGNORE so a duplicate created event is a no-op."""
        row = {
            "work_order_id": work_order_id,
            "project_id": project_id,
            "milestone_id": milestone_id,
            "title": payload.get("title"),
            "work_order_type": payload.get("type"),
            "status": creation_status(work_order=True),
            "created_at": ts,
            "source_event_id": event_id,
            "last_event_id": event_id,
            "last_updated_at": now,
            "originating_symptom": payload.get("originating_symptom"),
            # THE QUEUE SORTS ON THIS. A priority that stopped at the payload would not
            # read oddly in a listing -- every work order would take the default and a
            # red `main` would sit behind a year of backlog. The fallback is the
            # declared default rather than NULL: the column is NOT NULL, and an older
            # event predating the field is not a missing value.
            # COERCED, NOT TRUSTED. An event is history and may carry anything, including
            # a priority this build does not declare -- an older spelling, a typo that got
            # past an earlier door, a hand-written replay. The column has a CHECK, and the
            # INSERT below is OR IGNORE so a duplicate created event is a no-op: SQLite's
            # OR IGNORE also SKIPS a row that violates a constraint, so an unrecognised
            # priority would not store a wrong label -- it would make the work order not
            # exist, with no row and no error. Measured, and caught by the payload-seam
            # test, which sets every key to a distinctive value.
            #
            # So an unknown level degrades to the default. That is the safe direction:
            # a work order in the wrong queue position is findable, one that silently
            # never materialised is not. The refusal lives at the authoring door, in
            # create_work_order, where it can say what objected.
            "priority": _coerce_priority(payload.get("priority")),
            # DESCRIPTION WAS DROPPED END TO END. The emitter left it out of the payload
            # and this handler never read it, so every work order authored through
            # `ds work-order create` stored an empty description -- measured on the live
            # authority: 443 of 920 work orders empty, and 18 of the 19 created since
            # 2026-09-01. The scope, the evidence and the reasoning an author typed were
            # accepted by the CLI and discarded.
            #
            # That is also why edit attribution had to guess. The module boundary lives
            # as a "Module boundary:" clause INSIDE the description, so with the
            # description dropped a boundary could not be declared at all -- 0 of 25
            # in-progress work orders had one, not because authors forgot but because it
            # was impossible. The recency fallback then stamped every edit in a project
            # with whichever work order started last, and the operator had to bypass
            # enforcement to end a session.
            "description": payload.get("description"),
        }
        # INSERT OR IGNORE preserves an existing skeleton row written by an
        # out-of-order event while still recording source_event_id on a
        # genuinely new row.  We then patch the fields the skeleton lacked.
        conn.execute(
            f"""
            INSERT OR IGNORE INTO {_TABLE}
                (work_order_id, project_id, milestone_id, title, work_order_type,
                 status, created_at, source_event_id, last_event_id, last_updated_at,
                 originating_symptom, description, priority)
            VALUES
                (:work_order_id, :project_id, :milestone_id, :title, :work_order_type,
                 :status, :created_at, :source_event_id, :last_event_id, :last_updated_at,
                 :originating_symptom, :description, :priority)
            """,
            row,
        )
        # If the row already existed (skeleton from out-of-order event), fill
        # in the fields that only the created event carries.  work_order_type is
        # patched via COALESCE so a skeleton row that arrived without a type is
        # backfilled from the created event — the WorkOrderProjection type-drop fix.
        conn.execute(
            f"""
            UPDATE {_TABLE}
            SET project_id           = COALESCE(project_id, :project_id),
                milestone_id         = COALESCE(milestone_id, :milestone_id),
                title                = COALESCE(title, :title),
                work_order_type      = COALESCE(work_order_type, :work_order_type),
                created_at           = COALESCE(created_at, :created_at),
                source_event_id      = COALESCE(source_event_id, :source_event_id),
                originating_symptom  = COALESCE(originating_symptom, :originating_symptom),
                priority             = COALESCE(priority, :priority),
                last_updated_at      = :last_updated_at
            WHERE work_order_id = :work_order_id
            """,
            row,
        )
        return 1

    def _handle_status_only(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        event_type: str,
        event_id: str,
        now: str,
    ) -> int:
        """The three statuses between working and done: in_review, pushed, ci_issues.

        ONE HANDLER, because they differ only in the status they land on and that status
        comes from the vocabulary rather than from here. Three near-identical handlers
        would be three places for a status to be spelled inline, which is what
        `status_for` exists to stop.

        `started_at` is deliberately untouched. A work order returning from review or from
        a CI failure was started once; overwriting that timestamp would reset the clock on
        every round trip and lose how long the work actually took -- and the round trips
        are the thing worth measuring.
        """
        row = {
            "work_order_id": work_order_id,
            "status": status_for(event_type, work_order=True),
            "last_event_id": event_id,
            "last_updated_at": now,
        }
        # A CI FAILURE IS A BLOCKER, DERIVED RATHER THAN CHOSEN. Main being red is a fact,
        # not a judgement about urgency -- the work is on the default branch and the
        # default branch is failing. Deriving it here is also what stops the level being
        # something an agent selects: a priority any writer can pick is `blocker` within a
        # week, which is the same reason the rule registry makes its escape cost twenty
        # characters.
        if event_type == "work_order.ci_failed":
            row["priority"] = "blocker"
        return self.safe_upsert(conn, _TABLE, row, conflict_key="work_order_id")

    def _handle_started(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        event_id: str,
        ts: str,
        now: str,
    ) -> int:
        return self.safe_upsert(
            conn,
            _TABLE,
            {
                "work_order_id": work_order_id,
                "status": status_for("work_order.started", work_order=True),
                "started_at": ts,
                "last_event_id": event_id,
                "last_updated_at": now,
            },
            conflict_key="work_order_id",
        )

    def _handle_blocked(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        payload: dict,
        event_id: str,
        ts: str,
        now: str,
    ) -> int:
        block_reason = payload.get("reason") or payload.get("block_reason")
        row = {
            "work_order_id": work_order_id,
            "status": status_for("work_order.blocked", work_order=True),
            "blocked_at": ts,
            "block_reason": block_reason,
            "last_event_id": event_id,
            "last_updated_at": now,
        }
        # The phase unblock returns to, rebuilt from the event on replay.
        if remembers_block_phase(conn):
            row["blocked_from_status"] = _open_phase(payload.get("from_status"))
        return self.safe_upsert(conn, _TABLE, row, conflict_key="work_order_id")

    def _handle_unblocked(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        payload: dict,
        event_id: str,
        ts: str,
        now: str,
    ) -> int:
        """Back to the phase the work order was blocked from.

        The event says where (`to_status`), and that wins: it is what the writer did. An
        event from before that key existed falls back to the phase the blocked event
        recorded, then to `in_progress` -- what unblock always did.
        """
        remembers = remembers_block_phase(conn)
        back_to = _open_phase(payload.get("to_status"))
        if back_to is None and remembers:
            recorded = conn.execute(
                f"SELECT blocked_from_status FROM {_TABLE} WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            back_to = _open_phase(recorded[0]) if recorded else None
        row = {
            "work_order_id": work_order_id,
            "status": back_to or status_for("work_order.unblocked", work_order=True),
            "unblocked_at": ts,
            "block_reason": None,
            "last_event_id": event_id,
            "last_updated_at": now,
        }
        if remembers:
            row["blocked_from_status"] = None
        return self.safe_upsert(conn, _TABLE, row, conflict_key="work_order_id")

    def _handle_reopened(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        event_id: str,
        ts: str,
        now: str,
    ) -> int:
        """A closed work order returns to work, and a replay can now reproduce that.

        WO 1364e05e. `reopen_work_order` wrote status='in_progress' directly and emitted
        `work_order.reopened`, which was registered nowhere and consumed by nothing -- so
        a rebuild reverted every reopened work order to `closed`, the last status a
        consumed event had set. The same shape that left 53 work orders at an unreachable
        `cancelled`, in the sibling nobody checked. Measured 2026-09-11: 2 such events on
        the live authority.

        `closed_at` is cleared deliberately. A row that is open again while still carrying
        the timestamp of the close it undid is the kind of half-reverted state a reader
        cannot interpret -- and `closed_at` is what several callers use to mean "this
        finished".
        """
        return self.safe_upsert(
            conn,
            _TABLE,
            {
                "work_order_id": work_order_id,
                "status": status_for("work_order.reopened", work_order=True),
                "closed_at": None,
                "last_event_id": event_id,
                "last_updated_at": now,
            },
            conflict_key="work_order_id",
        )

    def _handle_closed(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        event_id: str,
        ts: str,
        now: str,
    ) -> int:
        return self.safe_upsert(
            conn,
            _TABLE,
            {
                "work_order_id": work_order_id,
                "status": status_for("work_order.closed", work_order=True),
                "closed_at": ts,
                "last_event_id": event_id,
                "last_updated_at": now,
            },
            conflict_key="work_order_id",
        )

    def _handle_cancelled(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        event_id: str,
        ts: str,
        now: str,
    ) -> int:
        """Abandoned, and still visible as abandoned.

        WO 20796691. `cancelled` was a status 53 work orders HELD that no event could
        produce, because the gap drain wrote it with a bare UPDATE and emitted nothing.
        A rebuild therefore reverted each of them to whatever their last handled event
        said -- reopening work someone had deliberately abandoned.

        Deliberately NOT folded into `_handle_deleted`. Deleted means the row should not
        be there; cancelled means the work was real and is not going to happen, which a
        reader needs to be able to tell apart.
        """
        return self.safe_upsert(
            conn,
            _TABLE,
            {
                "work_order_id": work_order_id,
                "status": status_for("work_order.cancelled", work_order=True),
                "closed_at": ts,
                "last_event_id": event_id,
                "last_updated_at": now,
            },
            conflict_key="work_order_id",
        )

    def _handle_deleted(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        event_id: str,
        now: str,
    ) -> int:
        return self.safe_upsert(
            conn,
            _TABLE,
            {
                "work_order_id": work_order_id,
                "status": status_for("work_order.deleted", work_order=True),
                "last_event_id": event_id,
                "last_updated_at": now,
            },
            conflict_key="work_order_id",
        )

    # ── Out-of-order helper ───────────────────────────────────────────────────

    def _ensure_skeleton(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        project_id: str | None,
        now: str,
    ) -> None:
        """INSERT OR IGNORE a minimal row so subsequent UPSERTs never fail.

        This fires only when a non-created event arrives before work_order.created.
        The skeleton's sparse fields will be backfilled when created arrives.
        """
        conn.execute(
            f"""
            INSERT OR IGNORE INTO {_TABLE}
                (work_order_id, project_id, status, last_updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (work_order_id, project_id, creation_status(work_order=True), now),
        )
