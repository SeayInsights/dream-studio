"""Tests for Phase 18.2 gap closure + popup refactor.

Three fixes:
  Fix 1 (pre-existing): unblock_work_order() emits work_order.unblocked
  Fix 2 (pre-existing): Design brief mutations emit canonical events
  Fix 3 (this WO): _repo_stack_evidence() removed from /details critical path

Both Fix 1 and Fix 2 were already present in current code — the audit's findings
were based on a stale inventory. These tests verify the current state is correct.
Fix 3 removes the 40-120s filesystem walk from the popup load path.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parents[2]


# ── Fix 1: unblock_work_order emits canonical event ──────────────────────


class TestFix1UnblockWorkOrder:
    def test_unblock_emits_canonical_event(self):
        """unblock_work_order() must contain work_order.unblocked emit call."""
        source = (REPO_ROOT / "core/work_orders/mutations.py").read_text(encoding="utf-8")
        assert (
            "work_order.unblocked" in source
        ), "unblock_work_order() must emit work_order.unblocked canonical event"

    def test_unblock_uses_spool_writer(self):
        """unblock_work_order() must use spool.writer for event emission."""
        source = (REPO_ROOT / "core/work_orders/mutations.py").read_text(encoding="utf-8")
        fn_start = source.find("def unblock_work_order(")
        fn_end = source.find("\ndef ", fn_start + 1)
        fn_body = source[fn_start:fn_end]
        assert (
            "spool.writer" in fn_body or "_spool_writer" in fn_body
        ), "unblock_work_order() must use spool writer for event emission"
        assert "work_order.unblocked" in fn_body


# ── Fix 2: Design brief mutations emit canonical events ───────────────────


_BRIEF_DML = re.compile(
    r"(INSERT\s+(OR\s+\w+\s+)?INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+business_design_briefs",
    re.IGNORECASE,
)


def direct_brief_writes(source: str) -> list[str]:
    """Every string literal in ``source`` that is INSERT/UPDATE/DELETE against
    business_design_briefs.

    Whole module, every literal (plain, implicitly concatenated, the constant parts of an
    f-string, a SQL held in a variable first): the old guard sliced the public functions'
    text, so a direct UPDATE added to a helper passed it.
    """
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _BRIEF_DML.search(node.value):
                found.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            text = "".join(
                v.value
                for v in node.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            )
            if _BRIEF_DML.search(text):
                found.append(text)
    return found


class TestFix2DesignBriefEmits:
    """The mutations never write business_design_briefs themselves: DesignBriefProjection
    is the sole writer. What each function emits, and that the effect lands, is asserted
    by running them (tests/unit/test_design_brief_sync.py); this class holds the static
    guards that cannot be a behaviour test."""

    def test_design_brief_events_in_registry(self):
        """All design_brief.* event types must be registered."""
        source = (REPO_ROOT / "config/event_type_registry_entries_business.py").read_text(
            encoding="utf-8"
        )
        for event_type in ("design_brief.created", "design_brief.updated", "design_brief.locked"):
            assert event_type in source, (
                f"Event type {event_type!r} must be registered in "
                "config/event_type_registry_entries_business.py"
            )

    def test_the_mutations_module_has_no_direct_write_anywhere(self):
        source = (REPO_ROOT / "core/design_briefs/mutations.py").read_text(encoding="utf-8")
        assert direct_brief_writes(source) == [], (
            "core/design_briefs/mutations.py must not INSERT/UPDATE/DELETE "
            "business_design_briefs anywhere: DesignBriefProjection applies every change "
            "from the canonical event."
        )

    @pytest.mark.parametrize(
        "snippet",
        [
            'conn.execute("UPDATE business_design_briefs SET status = 1")',
            'conn.execute("insert into business_design_briefs (a) values (1)")',
            'conn.execute("INSERT OR IGNORE INTO business_design_briefs (a) VALUES (1)")',
            'conn.execute("DELETE FROM business_design_briefs")',
            'conn.execute("UPDATE business_design_briefs " "SET status = 1")',
            'sql = "UPDATE business_design_briefs SET x = 1"; conn.execute(sql)',
            'conn.execute(f"UPDATE business_design_briefs SET {field} = ?")',
            "def helper(conn):\n    conn.execute('UPDATE business_design_briefs SET x = 1')",
        ],
    )
    def test_the_guard_sees_a_direct_write_wherever_it_hides(self, snippet):
        assert direct_brief_writes(snippet), snippet

    def test_the_guard_ignores_reads(self):
        read = 'conn.execute("SELECT status FROM business_design_briefs WHERE brief_id = ?")'
        assert direct_brief_writes(read) == []


# ── Fix 3: _repo_stack_evidence not on critical path ─────────────────────


# ── Compliance: no filesystem walks in dashboard handlers ─────────────────
