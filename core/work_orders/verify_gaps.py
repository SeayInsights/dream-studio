"""Gap generation, dedup, and gap-work-order insertion for work-order verify.

WO-GF-WO-LIFECYCLE: split from ``core/work_orders/verify.py``. Holds the
grader-output-to-gap conversion helpers, the invented-threshold filter, the
stable gap-key/category dedup machinery, and the authority INSERT of spawned
gap work orders/tasks. No logic changes — extracted verbatim from the
original module.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from datetime import UTC, datetime
from typing import Any
from core.work_orders.task_status import creation_status, status_for

#: This repo's root, used only to confirm that a path a finding NAMES actually
#: exists before attribution is judged on it. A finding about another project's
#: files will not resolve here, and `paths_named` returns [] rather than a guess --
#: attribution then reports UNKNOWN, which is the honest answer.
REPO_ROOT = Path(__file__).resolve().parents[2]

# ── Gap generation helpers ──────────────────────────────────────────────────────


def normalise_falsification_scenarios(payload: Any) -> tuple[list[dict[str, Any]], int]:
    """Coerce a falsification grader's ``scenarios`` into ``(well_formed, malformed_count)``.

    ONE shared normaliser because the payload has TWO readers, and the first fix
    hardened only one of them (gap WO 66e7ebc8): ``_falsification_to_gaps`` was
    guarded while ``verify_main``'s ``_unverified`` comprehension still called
    ``.get()`` on every element, so the very reply the WO was about still raised
    AttributeError inside verify's OPEN authority transaction. Two copies of a
    shape contract is how one of them stays wrong.

    A live grader can return prose (``["crash mid write is untested"]``), a bare
    scenario object instead of a list, or another command's JSON entirely. Non-dict
    entries are skipped and COUNTED — the count is reported downstream, because
    silently dropping unparseable entries makes a narrowed enumeration
    indistinguishable from a complete one.
    """
    if isinstance(payload, dict):  # a single scenario object, not a list
        payload = [payload]
    elif not isinstance(payload, list):
        return [], 0
    well_formed = [s for s in payload if isinstance(s, dict)]
    return well_formed, len(payload) - len(well_formed)


def _falsification_to_gaps(scenarios: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Error-severity PROPOSED scenarios → one gap WO carrying the missing tests.

    WO-FALSIFY-FIRST-PASS. Only PROPOSED-and-error scenarios spawn: the analyst
    has said the worst-case IS testable and no test exists, which is exactly
    actionable work. COVERED needs nothing; UNVERIFIED has nothing to write yet
    and is recorded in the unverified-risks ledger instead (named, not silent).
    The gap category is stable (``missing-adversarial-tests``) so re-verifies
    dedup against the same spawn rather than breeding duplicates.

    Shape-tolerant via the shared normaliser above — see its docstring for why
    that is shared rather than inlined here.
    """
    well_formed, malformed_count = normalise_falsification_scenarios(scenarios)
    actionable = [
        s for s in well_formed if s.get("status") == "PROPOSED" and s.get("severity") == "error"
    ]
    if not actionable:
        return []
    tasks = [
        {
            "title": (
                f"Add adversarial test: {s.get('scenario_class', 'unknown')} on "
                f"{s.get('surface', 'unknown surface')}"
            ),
            "description": (
                f"Worst case: {s.get('scenario', '')}\n" f"Proposed test: {s.get('evidence', '')}"
            ),
            # THE DECLARED REASON THIS TASK IS ADMITTED ON (WO 175299fc). Admission was
            # seated on the spawn path in #713, and these tasks carried neither a criterion
            # nor a reason -- so the criterion check refused every one and the spawned work order
            # landed with ZERO tasks: a tracker with no work, and silently, because the
            # refusals went to `unfiled_findings` while the work order itself looked filed.
            # Caught only by tests/integration/test_falsification_pass.py, which sits
            # outside both the pre-push subset and the PR-smoke matrix, so it surfaced in
            # post-merge Full CI and nowhere earlier.
            #
            # The reason is not a formality: the deliverable IS the adversarial test, so no
            # executable criterion can name it before it exists. A TEST-CHECK pointing at an
            # unwritten node is WORSE than none -- close runs it, it fails, and the failure
            # reads as a defect in the work rather than in the criterion.
            "why": (
                "the deliverable is the adversarial test itself, so no executable criterion"
                " can name it before it exists; a TEST-CHECK on an unwritten node would fail"
                " at close and read as a defect in the work rather than in the criterion"
            ),
        }
        for s in actionable
    ]
    return [
        {
            "title": "Add missing adversarial tests for durable/reachable failure modes",
            "description": (
                f"{len(actionable)} error-severity worst-case scenario(s) are testable but "
                "untested (falsification analyst). See review-verdict.json "
                "falsification.scenarios for the full enumeration.\n"
                + (
                    f"NOTE: {malformed_count} scenario entr(ies) were malformed (not objects) "
                    "and could not be classified — the enumeration may be incomplete.\n"
                    if malformed_count
                    else ""
                )
                + "[gap-category: missing-adversarial-tests]"
            ),
            "work_order_type": "cleanup",
            "tasks": tasks,
        }
    ]


# A grader reports "I could not judge this" through these values. None of them locate a
# defect, and a finding that cannot be located cannot be fixed.
_UNLOCATABLE = frozenset({"", "n/a", "na", "none", "null", "unknown", "-"})


def _looks_like_a_path(value: str) -> bool:
    """Does this string point at a file a person could open?"""
    if not value or value in _UNLOCATABLE:
        return False
    return "/" in value or "\\" in value or bool(re.search(r"\.[a-z0-9]{1,5}$", value))


def _leading_token(value: str) -> str:
    """The first word of a field, before any ``:``, comma or space.

    A live grader writes the sentinel as the START of a sentence, not as the whole field.
    """
    return re.split(r"[:\s,]", value.strip(), maxsplit=1)[0].strip().lower()


def _violation_is_locatable(violation: dict[str, Any]) -> bool:
    """Does this violation name something a person could go and fix?

    EXACT MATCHING WAS NOT ENOUGH, AND MY OWN TEST HID IT. The first cut asked whether
    ``rule``/``file`` were exactly in a sentinel set. The live grader writes the sentinel
    as the beginning of a SENTENCE — the real stored value was
    ``rule = "N/A: independent review unverifiable - no diff provided"``, ``file = "N/A"``
    — so the exact check passed it and the nonsense work order was still reachable. Driven
    against that real value it reproduced work order 58e21003's task title verbatim:
    "Fix N/A: independent review unverifiable - no diff provided in N/A".

    I had quoted that exact string in the work order description and then tested against
    ``rule = "N/A"``, a simplified version I invented — the derive-the-fixture-from-the-
    real-artifact rule, broken by me in the very fix meant to enforce honesty about
    findings. Found by the falsification analyst reading this diff.

    Now: locatable when the ``file`` looks like a path, OR the ``rule``'s LEADING TOKEN is
    a real rule name rather than a sentinel.
    """
    rule = str(violation.get("rule") or "").strip()
    file = str(violation.get("file") or "").strip().lower()
    if _looks_like_a_path(file):
        return True
    token = _leading_token(rule)
    return bool(token) and token not in _UNLOCATABLE


# WO-MULTIROOT-REVIEW: a task title names the DEFECT, not the rule that caught it.
#
# `f"Fix {rule} in {file}"` was fine while rules were short identifiers ("Rule 3:
# business_* writes"). The SDLC baseline replaced them with descriptive standards, so the
# same template pasted a paragraph into a title:
#
#   "Fix Rule 6: NO DEAD CODE (a mechanism that cannot be invoked by the surface it was
#    built for) in core/work_orders/verify_main.py"
#
# The finding underneath was correct and severe. The label made it look like noise, which
# is the operator's "reviewer surfaces nonsense" complaint arriving from the other
# direction: not a bad finding, an unreadable one.
_TITLE_MAX = 96
# Above this, a rule name is a described standard rather than an identifier, and
# belongs in the description instead of the title.
_SHORT_RULE_MAX = 48


def _short_rule(rule: str) -> str:
    """The rule's IDENTIFIER, dropping the descriptive clause after the first colon.

    "NO DEAD CODE: code added with no caller, ..." -> "NO DEAD CODE"
    "Rule 3: business_* writes"                    -> "Rule 3"

    Both forms appear: DS's own profile uses the second, the SDLC baseline the first.
    """
    head = rule.split(":", 1)[0].strip()
    # A leading "(clause)" or stray punctuation is not an identifier.
    return head if head and len(head) <= 48 else rule[:48].strip()


def _violation_task_title(violation: dict[str, Any]) -> str:
    """A triageable title: what is wrong, and where.

    Prefers the grader's ``detail`` -- a sentence about the actual defect -- over the rule
    name. Falls back to the rule identifier when no detail was supplied, because a short
    rule name plus a file still beats "violation".
    """
    detail = str(violation.get("detail") or "").strip()
    file_name = str(violation.get("file") or "").strip()
    rule = str(violation.get("rule") or "").strip()

    # A SHORT rule name IS the informative part -- "Fix Rule 3: business_* writes in
    # core/x.py" tells an operator exactly what to look at, and leading with the detail
    # instead ("ad-hoc write (core/x.py)") is strictly vaguer. Caught by an existing test
    # objecting to this change, and the test was right.
    #
    # The defect was never "rule names in titles". It was DESCRIPTIVE rule names: the SDLC
    # baseline states each standard as a sentence, so the same template pasted a paragraph
    # into a title. So the threshold is on length, and the short case is left alone.
    if rule and len(rule) <= _SHORT_RULE_MAX:
        return f"Fix {rule} in {file_name or 'unknown'}"[:_TITLE_MAX]

    if detail:
        # First sentence or clause, whichever comes first — graders write both.
        lead = detail.split(". ")[0].split(" -- ")[0].strip().rstrip(".")
        if lead:
            suffix = f" ({file_name})" if file_name and file_name not in lead else ""
            budget = _TITLE_MAX - len(suffix)
            if len(lead) > budget:
                lead = lead[: max(0, budget - 1)].rstrip() + "\u2026"
            return f"{lead}{suffix}"

    short = _short_rule(rule) if rule else "violation"
    where = file_name or "unknown"
    return f"Fix {short} in {where}"[:_TITLE_MAX]


def _violations_to_gaps(
    violations: list[dict[str, Any]],
    coverage_gaps: list[dict[str, Any]],
    migration_gaps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    gaps: list[dict[str, Any]] = []
    # AN UNREVIEWABLE FINDING IS NOT WORK. Measured: the correctness grader reported
    # "independent review unverifiable — no diff provided" because it could not reach the
    # target repo, and the spawner turned that into work order 58e21003 with the task
    # "Fix N/A: independent review unverifiable — no diff provided in N/A". The
    # reviewer's INABILITY to review was laundered into scheduled work.
    #
    # A violation with no locatable target — no rule, no file, or the literal "N/A" —
    # is the grader saying it could not judge. It belongs on the verdict, not in the
    # queue. A violation that names a real rule or file is untouched.
    violations = [v for v in violations if _violation_is_locatable(v)]
    if violations:
        tasks = [
            {
                "title": _violation_task_title(v),
                # The rule keeps its place HERE, where length is useful rather than
                # harmful — an operator triaging a list reads titles, not descriptions.
                "description": (
                    f"{v.get('detail', '')}\n\nRule: {v.get('rule', 'unspecified')}"
                    f"\nFile: {v.get('file', 'unspecified')}"
                ).strip(),
            }
            for v in violations
        ]
        gaps.append(
            {
                "title": "Fix architectural violations flagged by correctness grader",
                "description": (
                    f"{len(violations)} architectural rule violation(s) detected in diff. "
                    "See review-verdict.json correctness.violations for details."
                ),
                "work_order_type": "cleanup",
                "tasks": tasks,
            }
        )
    if coverage_gaps:
        tasks = [
            {
                "title": (
                    f"Add tests for {g.get('function', g.get('fn', 'function'))} "
                    f"in {g.get('file', 'unknown')}"
                ),
                "description": "No test coverage found for this function/command.",
            }
            for g in coverage_gaps
        ]
        gaps.append(
            {
                "title": "Add missing test coverage",
                "description": (
                    f"{len(coverage_gaps)} public function(s) or command(s) lack test coverage."
                ),
                "work_order_type": "infrastructure",
                "tasks": tasks,
            }
        )
    if migration_gaps:
        tasks = [
            {"title": g.get("item", "Fix migration gap"), "description": ""} for g in migration_gaps
        ]
        gaps.append(
            {
                "title": "Fix migration hygiene issues",
                "description": (
                    f"{len(migration_gaps)} migration hygiene issue(s) found. "
                    "See review-verdict.json correctness.migration_gaps."
                ),
                "work_order_type": "infrastructure",
                "tasks": tasks,
            }
        )
    return gaps


def _quality_issues_to_gaps(error_issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not error_issues:
        return []
    tasks = [
        {
            "title": (f"Fix {i.get('category', 'quality')} issue in {i.get('file', 'unknown')}"),
            "description": i.get("detail", ""),
        }
        for i in error_issues
    ]
    return [
        {
            "title": "Fix error-severity quality issues",
            "description": (
                f"{len(error_issues)} error-severity quality issue(s) detected. "
                "See review-verdict.json quality.issues."
            ),
            "work_order_type": "cleanup",
            "tasks": tasks,
        }
    ]


def _migration_risks_to_gaps(risks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    error_risks = [r for r in risks if r.get("severity") == "error"]
    if not error_risks:
        return []
    tasks = [
        {
            "title": f"Resolve {r.get('category', 'migration')} risk",
            "description": r.get("detail", ""),
        }
        for r in error_risks
    ]
    return [
        {
            "title": "Resolve migration safety risks",
            "description": (
                f"{len(error_risks)} error-severity migration risk(s) found. "
                "See review-verdict.json migration.risks."
            ),
            "work_order_type": "infrastructure",
            "tasks": tasks,
        }
    ]


# ── Gap WO insertion ────────────────────────────────────────────────────────────


# WO-SPAWN-LOOP-FIX: regex for numeric thresholds (line counts, coverage %, etc.)
# that a grader might fabricate. Used to reject gaps that invent a threshold absent
# from the explicit acceptance-criteria text.
_THRESHOLD_RE = re.compile(
    r"(?:<=|>=|<|>|≤|≥|under|below|at most|no more than|at least|over)?\s*\d+\s*"
    r"(?:lines?|%|percent|chars?|characters?|tokens?|loc)\b",
    re.IGNORECASE,
)


def _gap_category(gap: dict[str, Any]) -> str:
    """Return a stable category for a gap, independent of free-text phrasing.

    Prefers an explicit ``category`` field emitted by the grader. Falls back to a
    normalized form of the title (lowercased, alphanumerics only) so legacy gaps
    without a category still dedup against an identical title. Rephrased titles
    only dedup when the grader supplies a stable ``category`` (WO-SPAWN-LOOP-FIX T1).
    """
    explicit = (gap.get("category") or "").strip().lower()
    if explicit:
        return re.sub(r"[^a-z0-9]+", "-", explicit).strip("-")
    title = (gap.get("title") or "").strip().lower()
    return re.sub(r"[^a-z0-9]+", "-", title).strip("-")


# WO-GAP-DEDUPE-CLASS: generic advisory gap categories that are the SAME finding
# on any work order (they do not describe a specific WO's content). These dedup
# project-wide by category alone, so the class spawns at most one open tracking WO
# instead of a near-duplicate per reviewed WO. Content-specific categories
# (missing-tests, task-N-incomplete, …) stay scoped to the reviewed WO.
_ADVISORY_PROJECT_WIDE_CATEGORIES = frozenset(
    {
        "missing-behavioral-ac",
        # MEASURED 2026-08-21 on the live authority. These two classes produced 19 of
        # the 25 auto-spawned work orders since 08-19 — x11 and x8 — each with a
        # DISTINCT gap key differing only in the reviewed-WO id before the "::".
        # Verify created 118 work orders and closed 43 over three days; this is where
        # most of the difference came from.
        "add-missing-adversarial-tests-for-durable-reachable-failure-modes",
        "add-missing-test-coverage",
    }
)

#: Findings whose remedy is "write another test." They stay on the verdict.
#: They do not fail the work order and they do not become tasks. Filing them
#: as work is the loop: the next review grades the new test, names a scenario
#: the test does not cover, and files another test. None of those tests is the
#: outcome the work order was opened to deliver.
_TEST_DEMAND_CATEGORIES = frozenset(
    {
        "add-missing-adversarial-tests-for-durable-reachable-failure-modes",
        "add-missing-test-coverage",
        "missing-adversarial-tests",
        "missing-tests",
        "missing-test-coverage",
    }
)

_TEST_DEMAND_TASK_PREFIXES = (
    "add adversarial test",
    "add tests for",
    "add missing test",
)


def is_test_demand_gap(gap: dict[str, Any]) -> bool:
    """True when the gap's only demand is a new test of the change under review."""
    if _gap_category(gap) in _TEST_DEMAND_CATEGORIES:
        return True
    title = str(gap.get("title") or "").strip().lower()
    if "adversarial test" in title or "test coverage" in title:
        return True
    tasks = gap.get("tasks") or []
    if not tasks:
        return False
    return all(
        str(task.get("title") or "").strip().lower().startswith(_TEST_DEMAND_TASK_PREFIXES)
        for task in tasks
        if isinstance(task, dict)
    )


# How many open spawns of one category, across DIFFERENT reviewed work orders, before
# the class is treated as project-wide regardless of the allowlist above.
#
# The allowlist alone cannot hold: it enumerates the grader's canned phrasings, and a
# rephrasing produces a new category that fans out again — which is exactly what
# happened after WO-GAP-DEDUPE-CLASS added the first entry and two later phrasings
# sailed past it. At 2, an unrecognised class spawns at most twice before it
# self-corrects, whatever it is called next.
_PROJECT_WIDE_AFTER_N_OPEN_SPAWNS = 2


def _category_open_spawn_count(conn: Any, project_id: str, category: str) -> int:
    """Open spawned WOs for this category across DIFFERENT reviewed work orders.

    Counts by the category half of the ``[gap-key: <reviewed>::<category>]`` marker, so
    it answers "has this class already fanned out" without needing to know which
    reviewed WOs produced it. Failure to query returns 0 — a backstop that raises would
    break verify, and losing the backstop is a smaller harm than that.
    """
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM business_work_orders"
            " WHERE project_id = ? AND status IN ('created', 'in_progress')"
            "   AND instr(description, ?) > 0",
            (project_id, f"::{category}]"),
        ).fetchone()
    except Exception:  # noqa: BLE001 - a dedup backstop must never break a verify
        return 0
    return int(row[0]) if row and row[0] is not None else 0


def _gap_key(
    reviewed_work_order_id: str,
    gap: dict[str, Any],
    *,
    conn: Any = None,
    project_id: str | None = None,
) -> str:
    """Stable dedup key for a spawned gap.

    Normally (reviewed WO id + gap category), stored as a ``[gap-key: ...]`` marker
    on the spawned WO's description so later re-reviews recognize prior spawns
    regardless of title phrasing (T1). For generic advisory categories
    (``_ADVISORY_PROJECT_WIDE_CATEGORIES``) the reviewed-WO id is dropped so the
    class dedups project-wide — otherwise the same advisory finding respawns a
    near-duplicate WO on every reviewed WO (WO-GAP-DEDUPE-CLASS).

    WO-GAP-FANOUT adds the backstop the allowlist needed. Given ``conn`` and
    ``project_id``, a category that ALREADY has
    ``_PROJECT_WIDE_AFTER_N_OPEN_SPAWNS`` open spawns across different reviewed work
    orders becomes project-wide even when it is not on the list. Measured cause: the
    list held one entry while two unlisted classes produced 19 of 25 spawns in three
    days, each with its own reviewed-WO-scoped key.

    A CONTENT-SPECIFIC GAP STAYS SCOPED, and that is the point of the original design:
    "task 3 was never implemented" is about ONE work order and must not dedup against
    another's. The backstop only fires on a class that has demonstrably repeated, so a
    genuine per-WO finding is never merged away on its first or second appearance.
    """
    category = _gap_category(gap)
    if category in _ADVISORY_PROJECT_WIDE_CATEGORIES:
        return f"advisory::{category}"
    if conn is not None and project_id:
        if (
            _category_open_spawn_count(conn, project_id, category)
            >= _PROJECT_WIDE_AFTER_N_OPEN_SPAWNS
        ):
            return f"advisory::{category}"
    return f"{reviewed_work_order_id}::{category}"


def _gap_key_marker(gap_key: str) -> str:
    return f"[gap-key: {gap_key}]"


# How many distinct gap rounds a work order may absorb before the attach loop is called
# out. Chosen to bound, not to block: attaching keeps working past this, but silence does
# not. A bound nobody can see is the same defect as no bound.
_ATTACH_ROUNDS_BEFORE_PRESSURE = 3

# Written with an explicit newline escape in a named constant: an inline f-string with
# escaped newlines was mangled twice by shell quoting while this module was authored.
_GAP_ATTACHED_STAMP = "\n\n[gap-attached: {gap_key}]"

# Appended to a task whose canonical event could not be emitted, so a rebuild-fragile row
# does not look durable. business_tasks is a projection: the framework's default
# pre_rebuild does `DELETE FROM business_tasks` and replays events, so a row with no event
# survives only until the next rebuild.
# Recorded on a duplicate the drain cancels, so the consolidation is auditable and
# reversible rather than a silent disappearance.
_DRAINED_NOTE = (
    "\n\n[DRAINED {now}] Duplicate spawn of gap category {category!r}; consolidated into"
    " {keep}. Not work that was dropped — the same finding registered once per reviewed"
    " work order by a dedup key that was one field too specific."
)

_NO_EVENT_WARNING = (
    "\n\n[WARNING: no canonical event was emitted for this task — it will not survive a"
    " projection rebuild. Re-run verify once the spool is writable.]"
)


def _emit_creation(
    event_type: str, *, payload: dict[str, Any], trace: dict[str, Any], now: str
) -> bool:
    """Emit one creation event; return whether it actually landed.

    ONE EMITTER, BECAUSE COPYING THIS SHAPE IS THE DEFECT. Two functions in this module
    disagreed about whether creation goes through the event substrate: `_attach_gap_tasks`
    emitted, `_insert_gap_work_orders` did not, and the comment on the fixed one names the
    broken one as the shape it wrongly copied. Fixing the sibling by pasting the block a
    third time would reproduce exactly the condition that produced the bug -- three sites
    that must be kept in agreement by whoever remembers all three. There is now one site.

    `.to_dict()` because `spool.writer.write_event` takes a DICT; handing it the envelope
    object raises TypeError from `_validate_payload_keys`, and a caller's `except` then
    swallows it, so the emission reads as present and never once succeeds. That precise
    bug shipped here.

    Returns False rather than raising: a creation must never be lost because the spool is
    down. The caller is expected to mark the row rebuild-fragile instead of pretending it
    is durable.
    """
    try:
        import spool.writer as _spool_writer

        from canonical.events.envelope import CanonicalEventEnvelope

        _spool_writer.write_event(
            CanonicalEventEnvelope(
                event_type=event_type,
                session_id=None,
                payload=payload,
                timestamp=now,
                severity="info",
                trace={"domain": "sdlc", "attribution_status": "fully_attributed", **trace},
            ).to_dict()
        )
        return True
    except Exception:  # noqa: BLE001 - never lose a row because the spool is down
        return False


def _attached_gap_keys(conn: Any, work_order_id: str) -> set[str]:
    """Distinct gap keys already attached to this work order as tasks."""
    marker = "[gap-attached: "
    try:
        rows = conn.execute(
            "SELECT description FROM business_tasks WHERE work_order_id = ?", (work_order_id,)
        ).fetchall()
    except Exception:  # noqa: BLE001 - counting must never break a verify
        return set()
    keys: set[str] = set()
    for (desc,) in rows:
        text = desc or ""
        start = text.find(marker)
        if start >= 0:
            # Bound the key with named indices rather than an expression inside the
            # slice: black formats `text[a + b : c]` with spaces around the colon, which
            # flake8 reports as E203, and the two tools cannot both be satisfied inline.
            begin = start + len(marker)
            end = text.find("]", begin)
            if end > begin:
                keys.add(text[begin:end])
    return keys


def _attach_gap_tasks(
    conn: Any,
    *,
    work_order_id: str,
    project_id: str,
    tasks: list[dict[str, Any]],
    now: str,
    gap_key: str = "",
) -> dict[str, Any]:
    """Add a gap's tasks to a work order, if admission admits them.

    Returns ``{"added": int, "unfiled": [...]}``. Each unfiled entry names the task, the
    check that refused it and why, so the caller can surface it.

    THIS WAS THE STUB FACTORY. Every task attached here was written with
    ``acceptance_criteria: None`` -- a claim nobody can check, which is then marked done by
    reading. Measured on the live authority before this changed: 1766 of 3278 tasks (53%)
    carried no criterion, and this path produced most of them. Operator directive
    2026-09-10: "no stubs, only real registered work ... an independent reviewer of whether
    or not something can be added".

    WHY IT RETURNS WHAT IT REFUSED, rather than dropping it. A stub is a visible claim
    nobody can check; a finding discarded for lacking a criterion is an invisible one, and
    that is strictly worse. So a refusal is a REPORT: the finding survives in the return
    value and reaches the verdict, unfiled and named. The int return could not express
    that, which is why the shape changed.

    Still skips a task whose title is already on that work order, so re-reviewing does not
    accumulate duplicates of the same finding — the per-work-order equivalent of the
    gap-key dedup one level up.

    AND THE CRITERIA ALONGSIDE THE TITLES (WO f769de79). A grader that rewords a finding
    between rounds produces a new title carrying the same TEST-CHECK, which title dedup
    cannot see: measured, all 35 same-gap-key duplicate groups on the live authority differ
    by title. The duplicate check is now given both fields, so "already filed?" is asked of the
    criterion — the identity — as well as the label.

    OPEN TASKS ONLY. A criterion carried by a COMPLETE task is not outstanding work, and
    refusing against it would block re-filing a regression of something already fixed.
    """
    try:
        _rows = conn.execute(
            "SELECT title, acceptance_criteria, status FROM business_tasks"
            " WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchall()
        existing = {(r[0] or "").strip().lower() for r in _rows}
        # criterion -> the OPEN task title that holds it, so the observation can name the
        # sibling rather than only quote the shared check.
        existing_criteria = {
            (r[1] or "").strip(): (r[0] or "")
            for r in _rows
            if (r[2] or "") in ("pending", "in_progress") and (r[1] or "").strip()
        }
    except Exception:  # noqa: BLE001 - never break a verify over dedup bookkeeping
        existing = set()
        existing_criteria = {}

    from core.work_orders.admission import admit_task, paths_named

    wo_description = ""
    try:
        _row = conn.execute(
            "SELECT description FROM business_work_orders WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        wo_description = (_row[0] if _row else "") or ""
    except Exception:  # noqa: BLE001 - a missing description means attribution is unknown
        wo_description = ""

    added = 0
    unfiled: list[dict[str, Any]] = []
    # ADMITTED AND NOT UNREMARKED. A lane that reports UNKNOWN does not refuse, so the task
    # is filed -- and if the unknown stopped there it would be a lane whose only effect is
    # on a code path nobody reaches, which is the mechanism-with-no-caller shape three work
    # orders in this milestone were opened for. The observation rides out beside `unfiled`.
    noted: list[dict[str, Any]] = []
    for task in tasks:
        title = str(task.get("title", "") or "")
        if title.strip().lower() in existing:
            continue

        # ADMISSION DECIDES WHETHER THIS MAY BE FILED AT ALL.
        _criteria = task.get("acceptance_criteria")
        _verdict = admit_task(
            title=title,
            acceptance_criteria=_criteria,
            why=task.get("why"),
            work_order_description=wo_description,
            existing_titles=existing,
            existing_criteria=existing_criteria,
            target_paths=paths_named(
                f"{title} {task.get('description', '') or ''}", repo_root=REPO_ROOT
            ),
        )
        if not _verdict["admitted"]:
            unfiled.append(
                {
                    "title": title,
                    "description": task.get("description", "") or "",
                    "gap_key": gap_key,
                    "refusals": _verdict["refusals"],
                    "unknowns": _verdict["unknowns"],
                }
            )
            continue

        if _verdict["unknowns"]:
            noted.append(
                {
                    "title": title,
                    "gap_key": gap_key,
                    "unknowns": _verdict["unknowns"],
                }
            )

        task_id = str(uuid.uuid4())
        # The key rides the task so repeated attachment rounds are countable — title
        # dedup stops the SAME finding repeating, but says nothing about a NEW finding
        # every round, which is the loop this bounds.
        description = (task.get("description", "") or "") + (
            _GAP_ATTACHED_STAMP.format(gap_key=gap_key) if gap_key else ""
        )
        # WO 82f608ca: THE REASON THAT ADMITTED THIS TASK IS RECORDED, NOT SPENT.
        #
        # `why` was handed to admit_task for the decision and then dropped, so a task
        # admitted on a declared reason reached the authority with no trace of it --
        # indistinguishable from a stub, and counted as one by the blocking
        # task-criteria-baseline ceiling, whose only notion of "declared" is
        # DECLARED_PREFIX appearing in this description. The same bare-bypass-with-a-nicer-
        # spelling shape #706 fixed in the CLI, surviving in the gap path.
        #
        # Composed HERE rather than earlier because this is the value that reaches both
        # the row and the emitted event; a copy computed before this line would be a
        # variable nothing reads.
        if not _criteria:
            from core.work_orders.admission import compose_declared_reason

            description = compose_declared_reason(description, task.get("why"))

        # EMIT THE CANONICAL EVENT, NOT JUST THE ROW. business_tasks is a PROJECTION:
        # TaskProjection.target_tables == ["business_tasks"], and the framework's default
        # pre_rebuild does `DELETE FROM business_tasks` before replaying events. A row
        # written directly with no event therefore SURVIVES ONLY UNTIL THE NEXT REBUILD,
        # which would silently delete every attached gap task and take the reviewed work
        # order's remaining work with it.
        #
        # Found by the falsification analyst on this work order's own diff (partial_failure
        # on _attach_gap_tasks) — a data-loss defect I introduced hours earlier by copying
        # the shape of the sibling-spawn INSERT instead of the task-creation path in
        # mutations.py, which has always emitted task.created.
        _emitted = _emit_creation(
            "task.created",
            payload={
                "title": title,
                "description": description,
                "acceptance_criteria": _criteria,
                "status": "created",
            },
            trace={
                "project_id": project_id,
                "work_order_id": work_order_id,
                "task_id": task_id,
            },
            now=now,
        )

        # The row is still written directly, because verify holds an open transaction and
        # its callers read the tasks back immediately — waiting for ingestion would make
        # the attach invisible to the close gate that runs seconds later. The event above
        # is what makes it survive a rebuild; this is what makes it visible now.
        conn.execute(
            "INSERT INTO business_tasks"
            " (task_id, work_order_id, project_id, title, description,"
            "  status, acceptance_criteria, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                work_order_id,
                project_id,
                title,
                description,
                creation_status(),
                _criteria,
                now,
                now,
            ),
        )
        if not _emitted:
            # A row with no event is rebuild-fragile. Say so on the row itself rather
            # than letting it look durable.
            conn.execute(
                "UPDATE business_tasks SET description = description || ? WHERE task_id = ?",
                (
                    _NO_EVENT_WARNING,
                    task_id,
                ),
            )
        existing.add(title.strip().lower())
        # THE CRITERION JOINS THE SET THE SAME WAY THE TITLE DOES. Without this, dedup
        # holds only against what was already in the database, so one gap carrying two
        # rewordings of the same finding files both in a single pass -- the defect
        # surviving inside its own fix, one loop iteration apart.
        if _criteria and str(_criteria).strip():
            existing_criteria[str(_criteria).strip()] = title
        added += 1
    return {"added": added, "unfiled": unfiled, "noted": noted}


def _work_order_is_open(conn: Any, work_order_id: str) -> bool:
    """Is this work order still open, i.e. can a task be added to it?"""
    try:
        row = conn.execute(
            "SELECT status FROM business_work_orders WHERE work_order_id = ?", (work_order_id,)
        ).fetchone()
    except Exception:  # noqa: BLE001 - fall back to the spawning path rather than raise
        return False
    return bool(row) and row[0] in ("created", "in_progress")


def _filter_invented_threshold_gaps(
    gaps: list[dict[str, Any]], acceptance_text: str
) -> list[dict[str, Any]]:
    """Drop gaps that fabricate a numeric threshold absent from the AC text.

    A grader must only flag gaps against EXPLICIT acceptance criteria. If a gap's
    title/description/tasks introduce a numeric threshold (e.g. "<=50 lines",
    "90% coverage") that does not appear in *acceptance_text*, the gap is an
    invented threshold and is rejected (WO-SPAWN-LOOP-FIX T2).
    """
    ac_thresholds = {
        m.group(0).lower().replace(" ", "") for m in _THRESHOLD_RE.finditer(acceptance_text)
    }
    kept: list[dict[str, Any]] = []
    for gap in gaps:
        text_parts = [gap.get("title", ""), gap.get("description", "")]
        for task in gap.get("tasks", []):
            text_parts.append(task.get("title", ""))
            text_parts.append(task.get("description", ""))
        gap_text = " ".join(text_parts)
        gap_thresholds = {
            m.group(0).lower().replace(" ", "") for m in _THRESHOLD_RE.finditer(gap_text)
        }
        invented = gap_thresholds - ac_thresholds
        if invented:
            continue  # fabricated threshold not grounded in the AC — reject
        kept.append(gap)
    return kept


def drain_fanned_out_categories(
    conn: Any, project_id: str, *, apply: bool = False
) -> dict[str, Any]:
    """Collapse open spawns of one gap category down to the earliest.

    THE DRAIN, REPEATABLE. The first drain was a one-off script run by hand: it cancelled
    10 duplicates into 2 survivors and took the actionable queue from 126 to 116. A
    one-off cannot be re-run, and the backstop only trips at the second open spawn — so a
    class that fans out before it trips still needs collapsing, and the operator should not
    have to reconstruct a script to do it.

    Groups open work orders by the CATEGORY half of their ``[gap-key: <reviewed>::<cat>]``
    marker, keeps the earliest-created of each group, and cancels the rest with a reason
    naming the survivor. ``apply=False`` reports what it WOULD do and changes nothing —
    a destructive maintenance action should be previewable before it runs.

    BOTH FORMS OF A GAP ARE DRAINED. WO-GAP-FANOUT stopped gaps SPAWNING siblings by
    ATTACHING them as tasks to the work order that owns them, and the drain kept seeing only
    the spawned form. Measured 2026-09-08: ``ds work-order drain-gaps`` reported "No gap
    category has more than one open spawn. Nothing to drain." while 317 pending tasks sat on
    in-progress work orders and twelve titles appeared on two different work orders each --
    including one this very session had already satisfied on one of them. The fix moved the
    pressure from sibling work orders onto tasks and the tooling did not follow, so the
    warning was real and nothing could act on it.

    Attached duplicates are grouped by the same CATEGORY half of their
    ``[gap-attached: <reviewed>::<cat>]`` marker, ACROSS work orders: the whole point of the
    category key is that a generic finding ("add missing adversarial tests") is one piece of
    work however many reviews surfaced it, and keying on the reviewed work order is what
    made eleven duplicates carry eleven distinct keys in the first place.
    """
    rows = conn.execute(
        "SELECT work_order_id, title, description, created_at FROM business_work_orders"
        " WHERE project_id = ? AND status IN ('created', 'in_progress')"
        "   AND instr(description, '[gap-key: ') > 0"
        " ORDER BY created_at ASC",
        (project_id,),
    ).fetchall()

    marker = "[gap-key: "
    groups: dict[str, list[tuple[str, str]]] = {}
    for wo_id, title, description, _created in rows:
        text = description or ""
        start = text.find(marker)
        if start < 0:
            continue
        begin = start + len(marker)
        end = text.find("]", begin)
        if end <= begin:
            continue
        key = text[begin:end]
        category = key.split("::", 1)[1] if "::" in key else key
        groups.setdefault(category, []).append((wo_id, title or ""))

    plan: list[dict[str, Any]] = []
    for category, members in sorted(groups.items()):
        if len(members) < 2:
            continue
        survivor_id, survivor_title = members[0]
        plan.append(
            {
                "category": category,
                "keep": survivor_id,
                "title": survivor_title,
                "cancel": [wo_id for wo_id, _t in members[1:]],
            }
        )

    task_plan = _attached_drain_plan(conn, project_id)

    if apply:
        now = datetime.now(UTC).isoformat()
        for item in plan:
            for wo_id in item["cancel"]:
                # EMIT BEFORE THE UPDATE, because business_work_orders is a PROJECTION and
                # this bare UPDATE was the reason 53 work orders held a status no replay
                # could reach. WO 20796691 added `work_order.cancelled` for exactly this
                # write and an independent review found the event type had no producer:
                # the read side understood the status while the write side kept making it
                # unreconstructable. The sibling functions in this file were wired months
                # ago; this one was named as the cause and left alone.
                conn.execute(
                    "UPDATE business_work_orders SET status = ?, updated_at = ?,"
                    " description = COALESCE(description, '') || ? WHERE work_order_id = ?",
                    (
                        status_for("work_order.cancelled", work_order=True),
                        now,
                        _DRAINED_NOTE.format(now=now, category=item["category"], keep=item["keep"]),
                        wo_id,
                    ),
                )
                _emit_creation(
                    "work_order.cancelled",
                    payload={
                        "work_order_id": wo_id,
                        "project_id": project_id,
                        "reason": "drained as a duplicate spawn of category"
                        f" {item['category']}; kept {item['keep']}",
                    },
                    trace={"project_id": project_id, "work_order_id": wo_id},
                    now=now,
                )
        for item in task_plan:
            for task_id in item["cancel"]:
                conn.execute(
                    "UPDATE business_tasks SET status = ?, updated_at = ?,"
                    " description = COALESCE(description, '') || ? WHERE task_id = ?",
                    (
                        status_for("task.cancelled"),
                        now,
                        _DRAINED_NOTE.format(now=now, category=item["category"], keep=item["keep"]),
                        task_id,
                    ),
                )
                _emit_creation(
                    "task.cancelled",
                    payload={
                        "reason": "drained as a duplicate attachment of category"
                        f" {item['category']}; kept {item['keep']}",
                    },
                    trace={
                        "project_id": project_id,
                        # THE CANCELLED TASK'S OWN work order. `keep` is the surviving TASK
                        # id, so using it here put a task id in a work-order field and a
                        # replay that had lost the skeleton rebuilt the task under it.
                        "work_order_id": item["cancel_work_orders"][task_id],
                        "task_id": task_id,
                    },
                    now=now,
                )

    return {
        "applied": apply,
        "categories_fanned_out": len(plan),
        "would_cancel" if not apply else "cancelled": sum(len(i["cancel"]) for i in plan),
        "plan": plan,
        # The attached form is reported SEPARATELY rather than merged into `plan`: the two
        # cancel different things (a work order versus a task on one), and collapsing them
        # into one count is how a reader would think a work order had been cancelled when a
        # task was.
        "attached_categories_fanned_out": len(task_plan),
        "attached_would_cancel" if not apply else "attached_cancelled": sum(
            len(i["cancel"]) for i in task_plan
        ),
        "attached_plan": task_plan,
    }


def _attached_drain_plan(conn: Any, project_id: str) -> list[dict[str, Any]]:
    """Duplicate ATTACHED gap tasks, grouped by category across work orders.

    Only OPEN tasks on OPEN work orders: a cancelled or completed duplicate is already
    drained, and re-cancelling it would inflate the count with work nobody has to do.
    """
    marker = "[gap-attached: "
    try:
        rows = conn.execute(
            "SELECT t.task_id, t.work_order_id, t.title, t.description, t.created_at"
            " FROM business_tasks t"
            " JOIN business_work_orders w ON w.work_order_id = t.work_order_id"
            " WHERE w.project_id = ?"
            "   AND w.status IN ('created', 'in_progress')"
            "   AND t.status NOT IN ('complete', 'done', 'cancelled', 'deleted')"
            "   AND instr(t.description, ?) > 0"
            " ORDER BY t.created_at ASC",
            (project_id, marker),
        ).fetchall()
    except Exception:  # noqa: BLE001 - a maintenance preview must not break on an old schema
        return []

    groups: dict[str, list[tuple[str, str, str]]] = {}
    for task_id, wo_id, title, description, _created in rows:
        text = description or ""
        start = text.find(marker)
        if start < 0:
            continue
        begin = start + len(marker)
        end = text.find("]", begin)
        if end <= begin:
            continue
        key = text[begin:end]
        category = key.split("::", 1)[1] if "::" in key else key
        groups.setdefault(category, []).append((task_id, wo_id, title or ""))

    plan: list[dict[str, Any]] = []
    for category, members in sorted(groups.items()):
        if len(members) < 2:
            continue
        # A category duplicated WITHIN one work order is still a duplicate, but a category
        # appearing once on each of two work orders is the shape that motivated this: the
        # same generic finding attached twice because two reviews surfaced it.
        survivor_task, survivor_wo, survivor_title = members[0]
        plan.append(
            {
                "category": category,
                "keep": survivor_task,
                "keep_work_order": survivor_wo,
                "title": survivor_title,
                "cancel": [task_id for task_id, _wo, _t in members[1:]],
                "cancel_work_orders": {task_id: wo for task_id, wo, _t in members[1:]},
                "work_orders": sorted({wo for _t, wo, _ti in members}),
            }
        )
    return plan


def _insert_gap_work_orders(
    conn: Any,
    *,
    gaps: list[dict[str, Any]],
    project_id: str,
    milestone_id: str | None,
    reviewed_work_order_id: str,
    reviewed_wo_title: str,
    reviewed_wo_sequence: int | None,
    reviewed_wo_incomplete: bool = False,
) -> list[dict[str, Any]]:
    now = datetime.now(UTC).isoformat()
    spawned: list[dict[str, Any]] = []
    # Findings the spawn path refused, carried out the same way the attach path carries
    # its own: a refusal is a report, never a silent drop.
    unfiled_on_spawn: list[dict[str, Any]] = []

    base_seq = reviewed_wo_sequence or 0
    if milestone_id:
        max_seq_row = conn.execute(
            "SELECT MAX(sequence_order) FROM business_work_orders WHERE milestone_id = ?",
            (milestone_id,),
        ).fetchone()
        if max_seq_row and max_seq_row[0] is not None:
            base_seq = max(base_seq, max_seq_row[0])

    new_wo_counter = 0
    for gap in gaps:
        wo_type = gap.get("work_order_type", "cleanup")
        gap_title = gap["title"]
        gap_key = _gap_key(reviewed_work_order_id, gap, conn=conn, project_id=project_id)
        marker = _gap_key_marker(gap_key)

        # A PROJECT-WIDE key searches by the CATEGORY SUFFIX, not the whole marker, so
        # it merges into a prior scoped spawn of the same class instead of adding one
        # more beside it. Without this the class stabilised at THREE open work orders,
        # not two: at the moment the backstop flips, no `advisory::` marker exists yet,
        # so the lookup missed the two scoped siblings and minted a third. Measured by
        # the test, not reasoned about — it asserted 2 and got 3.
        #
        # It is also what drains the duplicates already in the queue: the next spawn of
        # a class that fanned out merges into one of them rather than extending the run.
        search_needle = f"::{_gap_category(gap)}]" if gap_key.startswith("advisory::") else marker

        # A GAP IN AN OPEN, INCOMPLETE WORK ORDER IS THAT WORK ORDER'S OWN UNFINISHED
        # WORK, so it becomes a TASK on it rather than a sibling (operator ruling,
        # 2026-08-26). Measured: of the 10 open reviewer spawns, five were findings
        # about the very work order under review. Spawning a sibling declares the
        # reviewed work order complete and re-homes its remainder — routing AROUND the
        # tasks_done gate that already refuses to close a work order with open tasks.
        #
        # TWO CONDITIONS, and the second was missing from the first cut. An existing
        # test caught it: a PASSING verify carrying a warning-severity gap would have
        # had blocking tasks attached to the work order it had just certified, so the
        # review's own approval could not be acted on. Attach only when the verdict says
        # the work is NOT done — that is what makes the gap "its own unfinished work"
        # rather than an advisory note about finished work.
        #
        # A closed reviewed work order also spawns a sibling: it has nowhere to put a
        # task.
        # WO-GAP-FANOUT REGRESSION FIX (caught by full CI on main, not by pre-push).
        #
        # PRIOR REMEDIATION IS CONSULTED FIRST. A gap whose earlier remediation work order
        # is CLOSED is already answered: that work order was gate-checked and
        # independently reviewed, and it is completion evidence the parent's own diff
        # cannot carry. Attaching the same finding again would re-open settled work and
        # loop forever.
        #
        # This lookup used to sit BELOW the attach branch, so once attaching was possible
        # it was unreachable, and test_closed_spawn_resolves_completion_gap plus
        # test_closed_gap_wo_resolves_verdict both broke. The attach behaviour is right;
        # its precedence was not.
        _prior = conn.execute(
            "SELECT work_order_id, status FROM business_work_orders"
            " WHERE project_id = ? AND instr(description, ?) > 0"
            " ORDER BY CASE status"
            "   WHEN 'in_progress' THEN 0 WHEN 'created' THEN 1 ELSE 2 END,"
            "   created_at ASC"
            " LIMIT 1",
            (project_id, search_needle),
        ).fetchone()
        _prior_is_settled = bool(
            _prior
            and _prior[1] not in ("created", "in_progress")
            and not gap_key.startswith("advisory::")
            and _prior[0] != reviewed_work_order_id
        )

        if (
            not _prior_is_settled
            and reviewed_wo_incomplete
            and _work_order_is_open(conn, reviewed_work_order_id)
        ):
            prior_rounds = _attached_gap_keys(conn, reviewed_work_order_id)
            _attach = _attach_gap_tasks(
                conn,
                work_order_id=reviewed_work_order_id,
                project_id=project_id,
                tasks=gap.get("tasks", [])
                or [{"title": gap_title, "description": gap["description"]}],
                now=now,
                gap_key=gap_key,
            )
            added = _attach["added"]
            # WHAT ADMISSION REFUSED TO FILE rides on the record, so a finding that
            # could not be admitted is visible and unfiled rather than invisible and
            # dropped. Omitted when empty so a clean attach reads clean.
            _unfiled = _attach["unfiled"]
            # AND WHAT WAS FILED WITH A QUESTION AGAINST IT. A shared acceptance criterion
            # is admitted and reported, because a restatement and two changes one check
            # covers are indistinguishable at admission time. Omitted when empty so a clean
            # attach still reads clean.
            _noted = _attach.get("noted") or []
            record: dict[str, Any] = {
                "work_order_id": reviewed_work_order_id,
                "title": gap_title,
                "type": wo_type,
                "gap_key": gap_key,
                "attached_to_reviewed": True,
                **({"unfiled_findings": _unfiled} if _unfiled else {}),
                **({"admission_unknowns": _noted} if _noted else {}),
                "tasks_added": added,
            }
            # BOUND THE ATTACH LOOP, VISIBLY. Attaching makes a failing verdict block the
            # close through tasks_done, which is honest — the work order genuinely is not
            # done. But verify -> attach -> fix -> verify -> attach a NEW finding is the
            # original complaint ("something else always gets surfaced") wearing a
            # blocking face instead of an inflating one. Title dedup stops the SAME
            # finding repeating and says nothing about a new one each round.
            #
            # This does not stop attaching. It stops the growth being SILENT, and names
            # the honest exit: carry the remainder rather than let one work order absorb
            # an unbounded number of reviews.
            rounds = len(prior_rounds | {gap_key})
            if rounds >= _ATTACH_ROUNDS_BEFORE_PRESSURE:
                record["attachment_pressure"] = (
                    f"this work order has absorbed gaps on {rounds} separate reviews."
                    " Consider carrying the remainder into a new work order and closing"
                    " this one at its true scope, rather than letting one work order"
                    " grow without bound."
                )
            spawned.append(record)
            continue

        # Dedup on the stable gap key, NOT the free-text title, scoped by project_id
        # so null-milestone gaps still dedup (T3). Match across ANY status so a closed
        # prior spawn is never re-spawned (T4 respawn cap). Prefer an open WO so we can
        # merge tasks into it; a closed match means skip-and-log.
        #
        # ONE LOOKUP, REUSED. This repeated the _prior query above verbatim. Two copies of
        # the same lookup can drift, and then the attach decision and the dedup decision
        # would disagree about what "prior" means -- while both still passed every test,
        # each being self-consistent. Same shape as the defects this work order exists to
        # fix, so it does not get to stay.
        existing_row = _prior

        _project_wide = gap_key.startswith("advisory::")
        if existing_row and existing_row[1] not in ("created", "in_progress") and not _project_wide:
            # T4 respawn cap: a prior spawn for THIS work order's finding already exists
            # and is closed. That finding was dealt with; never spawn it again.
            #
            # SCOPED TO THE WORK-ORDER-SPECIFIC KEY, and it was not before. A project-wide
            # key matches ANY status, so once the single tracking work order for a class
            # was CLOSED, every future gap of that class anywhere in the project took this
            # branch — its tasks inserted nowhere, the finding silently lost. Before the
            # project-wide key existed the reviewed-WO id kept the keys distinct, so a new
            # occurrence always spawned; making the class dedup project-wide introduced
            # the hole. Found by the falsification analyst on this work order's own diff
            # (empty_absent_state on _insert_gap_work_orders).
            #
            # "This finding was resolved" is only true for the instance that closed it. A
            # new occurrence elsewhere is new information and gets a fresh tracker below.
            spawned.append(
                {
                    "work_order_id": existing_row[0],
                    "title": gap_title,
                    "type": wo_type,
                    "gap_key": gap_key,
                    "respawn_suppressed": True,
                }
            )
            continue
        if existing_row and existing_row[1] not in ("created", "in_progress"):
            # Project-wide class whose only tracker is closed: fall through and spawn a
            # fresh one, but do not silently pretend nothing was here before.
            existing_row = None

        if existing_row:
            target_wo_id = existing_row[0]
            _merge = _attach_gap_tasks(
                conn,
                work_order_id=target_wo_id,
                project_id=project_id,
                tasks=gap.get("tasks", []),
                now=now,
            )
            spawned.append(
                {
                    "work_order_id": target_wo_id,
                    "title": gap_title,
                    "type": wo_type,
                    "gap_key": gap_key,
                    "merged_into_existing": True,
                    # This call site DISCARDED the return, which was an int and looked
                    # harmless to ignore. Now it can carry refusals, and a refusal nobody
                    # receives is the finding lost -- the one outcome worse than a stub.
                    #
                    # AND IT HAPPENED AGAIN, ONE KEY LATER. `noted` was added to the
                    # return and wired into the sibling call site above and not into this
                    # one, so a duplicate check observation on the merge branch was computed and
                    # dropped -- the fourth divergence between these two paths, committed
                    # inside the change that added the key, directly beneath a comment
                    # recording the lesson. Found by the independent review of cc54ab90,
                    # not by me. Both keys are read here now, and
                    # test_both_call_sites_report_the_same_keys fails if the two records
                    # ever carry different ones again.
                    **({"unfiled_findings": _merge["unfiled"]} if _merge["unfiled"] else {}),
                    **({"admission_unknowns": _merge.get("noted")} if _merge.get("noted") else {}),
                }
            )
        else:
            new_wo_id = str(uuid.uuid4())
            seq = base_seq + new_wo_counter + 1
            new_wo_counter += 1
            desc = (
                f"Spawned by review of '{reviewed_wo_title}' on {now[:10]}: "
                f"{gap.get('description', '')} {marker}"
            )
            # EMIT BEFORE INSERTING, because both tables are PROJECTIONS.
            # WorkOrderProjection.target_tables == ["business_work_orders"] and
            # TaskProjection.target_tables == ["business_tasks"]; neither overrides
            # pre_rebuild, so both inherit the framework default that does
            # `DELETE FROM <table>` before replaying. A row written here with no event was
            # therefore destroyed by the very tool you reach for to recover -- and this is
            # the spawn path, so what a rebuild would delete is every remediation work
            # order a review has ever raised.
            #
            # This function is the ORIGINAL of the shape `_attach_gap_tasks` was fixed for.
            # Its fix note named this function as the wrong pattern it had copied, and
            # nobody came back. Both now call one emitter, so the next fix cannot land in
            # one lane and miss its sibling.
            _wo_emitted = _emit_creation(
                "work_order.created",
                payload={
                    "title": gap_title,
                    "status": "created",
                    "type": wo_type or "",
                    "description": desc,
                },
                trace={
                    "project_id": project_id,
                    "milestone_id": milestone_id,
                    "work_order_id": new_wo_id,
                },
                now=now,
            )
            conn.execute(
                "INSERT INTO business_work_orders"
                " (work_order_id, project_id, milestone_id, title, description,"
                "  work_order_type, status, sequence_order, created_at, updated_at,"
                "  last_updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_wo_id,
                    project_id,
                    milestone_id,
                    gap_title,
                    desc if _wo_emitted else desc + _NO_EVENT_WARNING,
                    wo_type,
                    creation_status(work_order=True),
                    seq,
                    now,
                    now,
                    now,
                ),
            )
            # WO 175299fc: COUNTED, so a spawn that filed nothing cannot be silent.
            _proposed_here = len(gap.get("tasks", []) or [])
            _filed_here = 0
            for task in gap.get("tasks", []):
                task_id = str(uuid.uuid4())
                _task_title = task.get("title", "")
                _task_desc = task.get("description", "")
                _task_criteria = task.get("acceptance_criteria")

                # WO 82f608ca: THE SPAWN PATH ASKS ADMISSION TOO.
                #
                # `_attach_gap_tasks` has been gated by `admit_task` since the stub
                # factory was closed; this path -- its sibling, spawning tasks onto a NEW
                # work order -- called no admission check at all, so a review could file an
                # uncheckable claim by the other route and push the blocking
                # task-criteria-baseline ceiling upward. These two functions have now
                # diverged four times: twice on event emission, once on the criterion
                # column, and here on admission itself.
                #
                # A declared reason is COMPOSED INTO THE DESCRIPTION, not spent on the
                # decision, for the same reason it is in the attach path: the ceiling's
                # only notion of "declared" is DECLARED_PREFIX appearing there.
                from core.work_orders.admission import (
                    admit_task,
                    compose_declared_reason,
                    paths_named,
                )

                if not _task_criteria:

                    _task_desc = compose_declared_reason(_task_desc, task.get("why"))

                _spawn_verdict = admit_task(
                    title=_task_title,
                    acceptance_criteria=_task_criteria,
                    why=task.get("why"),
                    work_order_description=desc,
                    existing_titles=set(),
                    target_paths=paths_named(f"{_task_title} {_task_desc}", repo_root=REPO_ROOT),
                )
                if not _spawn_verdict["admitted"]:
                    # REPORTED, NOT DROPPED. A refused finding that vanishes is an
                    # invisible claim, which is strictly worse than a visible stub -- the
                    # rule the attach path already follows by returning what it refused.
                    unfiled_on_spawn.append(
                        {
                            "title": _task_title,
                            "description": _task_desc,
                            "gap_key": gap.get("gap_key", ""),
                            "refusals": _spawn_verdict["refusals"],
                            "unknowns": _spawn_verdict["unknowns"],
                            "spawned_work_order_id": new_wo_id,
                        }
                    )
                    continue
                _task_emitted = _emit_creation(
                    "task.created",
                    payload={
                        "title": _task_title,
                        "description": _task_desc,
                        "acceptance_criteria": task.get("acceptance_criteria"),
                        "status": "created",
                    },
                    trace={
                        "project_id": project_id,
                        "milestone_id": milestone_id,
                        "work_order_id": new_wo_id,
                        "task_id": task_id,
                    },
                    now=now,
                )
                # WO 82f608ca: THE CRITERION REACHES THE ROW, NOT ONLY THE EVENT.
                #
                # This INSERT omitted `acceptance_criteria` from its column list while the
                # event payload three lines above carried it, so every task spawned onto a
                # sibling work order landed with a NULL criterion no matter what the
                # reviewer had supplied. Its sibling `_attach_gap_tasks` has carried the
                # column all along -- the same two functions, diverged a third time, after
                # diverging on event emission twice before. The blocking
                # task-criteria-baseline gate counts exactly these rows, so a review run
                # pushed the authority toward a ceiling only a person could then lower by
                # hand, which is what happened on 2026-09-11 at 1776 against 1767.
                conn.execute(
                    "INSERT INTO business_tasks"
                    " (task_id, work_order_id, project_id, title, description,"
                    "  status, acceptance_criteria, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        new_wo_id,
                        project_id,
                        _task_title,
                        _task_desc if _task_emitted else _task_desc + _NO_EVENT_WARNING,
                        creation_status(),
                        _task_criteria,
                        now,
                        now,
                    ),
                )
                _filed_here += 1
            spawned.append(
                {
                    "work_order_id": new_wo_id,
                    "title": gap_title,
                    "type": wo_type,
                    "gap_key": gap_key,
                    "tasks_filed": _filed_here,
                    # SAID OUT LOUD when the event did not land: the row is then
                    # rebuild-fragile, and a caller reading a successful spawn should
                    # know which kind of row it got.
                    **({} if _wo_emitted else {"event_emitted": False}),
                    # AND SAID OUT LOUD WHEN THE TRACKER HAS NO WORK IN IT. Admission can
                    # refuse every proposed task, leaving a work order that looks
                    # successfully spawned and contains nothing. That is what #713 did to
                    # the falsification path, and it was found only by an integration test
                    # sitting outside every pre-merge subset -- seven merges later. A work
                    # order with no tasks violates the multiple-tasks rule this engine
                    # enforces everywhere else, so the record states it rather than leaving
                    # it to be noticed.
                    **(
                        {"all_tasks_refused": True, "refused_task_count": _proposed_here}
                        if _proposed_here and not _filed_here
                        else {}
                    ),
                }
            )

    # WO 82f608ca: WHAT WAS REFUSED COMES BACK WITH WHAT WAS FILED.
    #
    # `unfiled_on_spawn` was accumulated and never returned -- a list built, appended to,
    # and read by nothing, so a finding refused for lacking a criterion was silently
    # discarded. Task 4 called that outcome strictly worse than a visible stub, and the
    # fix for it shipped containing it. Its sibling `_attach_gap_tasks` has returned
    # `{"added": ..., "unfiled": [...]}` since refusals were introduced, for exactly this
    # reason: a refusal is a report, and a report nobody receives is a drop.
    #
    # THE FIELD NAME IS THE ONE THE CALLER ALREADY HARVESTS. verify_main builds
    # `unfiled_findings` from `s.get("unfiled_findings")` across spawned records, and a
    # first cut of this fix invented a second name and appended to the caller's list
    # directly -- above the line that assigns it, which is an UnboundLocalError on the
    # first spawn. The channel existed; it was not being filled.
    for record in spawned:
        record.setdefault("unfiled_findings", [])
    if unfiled_on_spawn:
        by_wo: dict[str, list[dict[str, Any]]] = {}
        for item in unfiled_on_spawn:
            by_wo.setdefault(item.get("spawned_work_order_id") or "", []).append(item)
        for record in spawned:
            record["unfiled_findings"] = by_wo.get(record.get("work_order_id") or "", [])
        # Refusals whose spawned work order is not in `spawned` (a dedup skip, say) would
        # otherwise vanish; they ride the first record rather than being dropped.
        orphaned = [
            item
            for item in unfiled_on_spawn
            if item.get("spawned_work_order_id") not in {r.get("work_order_id") for r in spawned}
        ]
        if orphaned and spawned:
            spawned[0].setdefault("unfiled_findings", []).extend(orphaned)
    return spawned
