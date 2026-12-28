"""WO-GAP-FANOUT: the verify plane must not create work faster than it can be closed.

MEASURED 2026-08-21 on the live authority, which is why this work order exists:

    work orders created 08-19..08-21 : 118
    closed in the same window        :  43      net +75, 140 open

    duplicate auto-spawned titles:
      x11  "Add missing adversarial tests for durable/reachable failure modes"
      x8   "Add missing test coverage"
    -> 19 of the 25 auto-spawned work orders were the SAME TWO findings.

ROOT CAUSE, proven rather than guessed: ``_gap_key`` returns
``{reviewed_work_order_id}::{category}``, so a generic finding gets a different key on
every reviewed work order. The eleven duplicates carried eleven distinct gap-key
markers, identical after the ``::``. Dedup worked exactly as written; the key was one
field too specific.

A PRIOR WORK ORDER FOUND THIS AND FIXED IT TOO NARROWLY. WO-GAP-DEDUPE-CLASS added
``_ADVISORY_PROJECT_WIDE_CATEGORIES`` — an allowlist that held exactly one entry while
two unlisted phrasings produced the fan-out above. So the allowlist is extended AND
backed by a rule that needs no prediction.

The operator's report was that something else always gets surfaced by the review agent,
and that this is why scheduled work does not get finished. That is not a reviewer being
unreasonable. It is 2.7 work orders created per one closed.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from core.work_orders.verify_gaps import (
    _violation_task_title,
    _ADVISORY_PROJECT_WIDE_CATEGORIES,
    _ATTACH_ROUNDS_BEFORE_PRESSURE,
    _PROJECT_WIDE_AFTER_N_OPEN_SPAWNS,
    _falsification_to_gaps,
    _gap_key,
    _insert_gap_work_orders,
    _violations_to_gaps,
)

#: Located from this file, which sits two levels under the repo root.
_REPO_ROOT = Path(__file__).resolve().parents[2]

_NOW = "2026-08-21T00:00:00+00:00"

# The exact titles measured in the live authority, so this suite tracks the real classes
# rather than invented ones.
_ADVERSARIAL = "Add missing adversarial tests for durable/reachable failure modes"
_COVERAGE = "Add missing test coverage"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "state" / "studio.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_database(path)
    return path


def _project(conn: sqlite3.Connection) -> str:
    project_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO business_projects"
        " (project_id, name, description, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (project_id, "P", "", "active", _NOW, _NOW),
    )
    return project_id


def _reviewed_wo(conn: sqlite3.Connection, project_id: str, status: str = "closed") -> str:
    """A reviewed work order. CLOSED by default, because spawning a sibling only happens
    for a closed reviewed work order — an OPEN one absorbs the gap as a task instead."""
    wo_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, work_order_type,"
        "  status, created_at, updated_at)"
        " VALUES (?,?,NULL,'reviewed','d','infrastructure',?,?,?)",
        (wo_id, project_id, status, _NOW, _NOW),
    )
    return wo_id


def _spawn(conn: sqlite3.Connection, project_id: str, reviewed: str, title: str) -> list[dict]:
    return _insert_gap_work_orders(
        conn,
        gaps=[{"title": title, "description": "d", "work_order_type": "cleanup", "tasks": []}],
        project_id=project_id,
        milestone_id=None,
        reviewed_work_order_id=reviewed,
        reviewed_wo_title="reviewed",
        reviewed_wo_sequence=1,
    )


def _open_count(conn: sqlite3.Connection, title: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM business_work_orders"
        " WHERE title = ? AND status IN ('created','in_progress')",
        (title,),
    ).fetchone()[0]


# ── Task 1: the generic class dedups project-wide ─────────────────────────────


def test_a_generic_class_spawns_once_project_wide(db):
    """The x11 case. Eleven different reviewed work orders, one tracking work order.

    Drives the real ``_insert_gap_work_orders`` against a real bootstrapped authority,
    because the defect lived in the interaction between the key and the lookup query — a
    stubbed spawner would have reproduced neither.
    """
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)

    for _ in range(11):
        _spawn(conn, project_id, _reviewed_wo(conn, project_id), _ADVERSARIAL)
    conn.commit()

    assert (
        _open_count(conn, _ADVERSARIAL) == 1
    ), "eleven reviewed work orders produced eleven duplicates before this fix"
    conn.close()


def test_the_second_measured_class_also_dedups(db):
    """The x8 case. Its producer (``coverage_gaps`` from the correctness grader) emits no
    severity field at all, so there is nothing to filter on — project-wide dedup is the
    correct control there rather than an invented severity filter."""
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    for _ in range(8):
        _spawn(conn, project_id, _reviewed_wo(conn, project_id), _COVERAGE)
    conn.commit()
    assert _open_count(conn, _COVERAGE) == 1
    conn.close()


def test_a_third_occurrence_self_corrects_without_an_allowlist_entry(db):
    """THE BACKSTOP, and the reason the allowlist alone cannot hold.

    WO-GAP-DEDUPE-CLASS added the allowlist with one entry; two later phrasings sailed
    past it and fanned out nineteen times. A class the grader has not phrased yet will do
    the same. So a category with N open spawns across different reviewed work orders
    becomes project-wide whatever it is called — bounding an unknown future class at N
    instead of leaving it unbounded.
    """
    unlisted = "Some phrasing nobody has predicted yet"
    assert "some-phrasing-nobody-has-predicted-yet" not in _ADVISORY_PROJECT_WIDE_CATEGORIES

    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    for _ in range(6):
        _spawn(conn, project_id, _reviewed_wo(conn, project_id), unlisted)
    conn.commit()

    open_now = _open_count(conn, unlisted)
    assert open_now == _PROJECT_WIDE_AFTER_N_OPEN_SPAWNS, (
        f"an unlisted class must self-correct at {_PROJECT_WIDE_AFTER_N_OPEN_SPAWNS},"
        f" got {open_now} open after six reviews"
    )
    conn.close()


# ── Task 2: a content-specific gap must STILL scope to its work order ─────────


def test_a_content_specific_gap_stays_scoped_to_its_work_order(db):
    """The converse, and the reason the key was written this way in the first place.

    A finding like "task 3 was never implemented" is about ONE work order. Widening
    everything to dedup project-wide would merge distinct per-WO findings and hide real
    work — strictly worse than the fan-out. The backstop only fires on a class that has
    demonstrably repeated, so a genuine per-WO gap is never merged on first appearance.
    """
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    wo_a, wo_b = _reviewed_wo(conn, project_id), _reviewed_wo(conn, project_id)

    gap_a = {"title": "Implement task 3 of the delivery boundary", "category": "task-3-boundary"}
    gap_b = {"title": "Implement task 3 of the hook accounting", "category": "task-3-hooks"}
    key_a = _gap_key(wo_a, gap_a, conn=conn, project_id=project_id)
    key_b = _gap_key(wo_b, gap_b, conn=conn, project_id=project_id)

    assert key_a.startswith(wo_a), "a content-specific gap keeps its reviewed-WO scope"
    assert key_b.startswith(wo_b)
    assert key_a != key_b, "two different per-WO findings must not collapse into one"
    conn.close()


def test_the_same_specific_gap_on_the_same_work_order_still_dedups(db):
    """Re-reviewing one work order must not duplicate its own findings — the original
    guarantee, unchanged by this fix."""
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id)  # closed: exercises the spawn path
    title = "Wire the specific thing this one work order missed"
    _spawn(conn, project_id, reviewed, title)
    _spawn(conn, project_id, reviewed, title)
    conn.commit()
    assert _open_count(conn, title) == 1
    conn.close()


def test_the_backstop_cannot_break_a_verify(db):
    """A dedup backstop that raises would take verify down with it, which is a worse
    outcome than the fan-out it prevents. An unusable connection degrades to the
    original per-WO key rather than erroring."""

    class Hostile:
        def execute(self, *_a, **_k):
            raise sqlite3.OperationalError("no such table")

    reviewed = str(uuid.uuid4())
    key = _gap_key(
        reviewed,
        {"title": "anything", "category": "anything"},
        conn=Hostile(),
        project_id="p",
    )
    assert key.startswith(reviewed), "it falls back to the scoped key instead of raising"


# ── Task 4: severity floor ────────────────────────────────────────────────────


def test_a_warning_severity_finding_does_not_spawn_a_work_order():
    """Already true for every producer that HAS a severity field, and pinned here because
    nothing asserted it.

    A warning that becomes a work order is how a reviewer's observation turns into
    scheduling debt. Warning-severity falsification scenarios stay in the
    unverified-risk ledger, which already exists and already surfaces at close.
    """
    warning_only = [
        {"status": "PROPOSED", "severity": "warning", "scenario": "a milder worst case"},
        {"status": "UNVERIFIED", "severity": "error", "scenario": "cannot be tested yet"},
    ]
    assert (
        _falsification_to_gaps(warning_only) == []
    ), "only error-severity PROPOSED scenarios may spawn work"

    with_error = [
        {"status": "PROPOSED", "severity": "error", "scenario": "crash mid-write is untested"},
    ]
    assert _falsification_to_gaps(with_error), "an error-severity testable gap still spawns"


# ── Gaps belong on the work order they were found in ──────────────────────────


def test_a_gap_on_an_open_work_order_becomes_a_task_on_it(db):
    """Operator ruling: stop registering work orders where tasks belong.

    Measured on the ten open reviewer spawns: five were findings about the very work
    order under review — its own unfinished work. Spawning a sibling declares the
    reviewed work order complete and re-homes its remainder, routing AROUND the
    tasks_done gate that already refuses to close a work order with open tasks.
    """
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")

    before = conn.execute(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id=?", (reviewed,)
    ).fetchone()[0]
    result = _insert_gap_work_orders(
        conn,
        gaps=[
            {
                "title": "Task 3 was never implemented",
                "description": "d",
                "work_order_type": "cleanup",
                "tasks": [
                    {
                        "title": "Implement task 3",
                        "description": "the remainder",
                        "acceptance_criteria": "TEST-CHECK: tests/unit/test_gap_fanout.py::test_placeholder",
                    }
                ],
            }
        ],
        project_id=project_id,
        milestone_id=None,
        reviewed_work_order_id=reviewed,
        reviewed_wo_title="reviewed",
        reviewed_wo_sequence=1,
        reviewed_wo_incomplete=True,  # the verdict said the work is not done
    )
    conn.commit()

    assert result and result[0]["attached_to_reviewed"] is True
    assert result[0]["work_order_id"] == reviewed, "the task lands on the reviewed work order"

    after = conn.execute(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id=?", (reviewed,)
    ).fetchone()[0]
    assert after == before + 1, "one task added to the reviewed work order"

    siblings = conn.execute(
        "SELECT COUNT(*) FROM business_work_orders WHERE project_id=? AND work_order_id != ?",
        (project_id, reviewed),
    ).fetchone()[0]
    assert siblings == 0, "and NO sibling work order was created"
    conn.close()


def test_a_gap_on_a_closed_work_order_still_spawns_a_sibling(db):
    """The converse, and the reason the spawning path must stay: a closed work order has
    nowhere to put a task, so its findings need somewhere to live."""
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id)  # closed by default

    result = _spawn(conn, project_id, reviewed, "A finding on already-closed work")
    conn.commit()

    assert not result[0].get("attached_to_reviewed")
    assert result[0]["work_order_id"] != reviewed, "a closed WO cannot absorb the task"
    assert _open_count(conn, "A finding on already-closed work") == 1
    conn.close()


def test_re_reviewing_does_not_duplicate_an_attached_task(db):
    """Re-running verify on the same open work order must not accumulate copies of the
    same finding — the per-work-order equivalent of the gap-key dedup one level up."""
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")
    gap = {
        "title": "A repeated finding",
        "description": "d",
        "work_order_type": "cleanup",
        "tasks": [
            {
                "title": "Do the missing thing",
                "description": "",
                "acceptance_criteria": "TEST-CHECK: tests/unit/test_gap_fanout.py::test_placeholder",
            }
        ],
    }
    for _ in range(4):
        _insert_gap_work_orders(
            conn,
            gaps=[gap],
            project_id=project_id,
            milestone_id=None,
            reviewed_work_order_id=reviewed,
            reviewed_wo_title="reviewed",
            reviewed_wo_sequence=1,
            reviewed_wo_incomplete=True,
        )
    conn.commit()

    n = conn.execute(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id=? AND title=?",
        (reviewed, "Do the missing thing"),
    ).fetchone()[0]
    assert n == 1, f"four reviews, one task — got {n}"
    conn.close()


# ── An unreviewable finding is not work ───────────────────────────────────────


def test_an_unlocatable_violation_does_not_become_work():
    """THE MEASURED NONSENSE CASE, verbatim from the authority.

    The correctness grader reported "independent review unverifiable — no diff
    provided" because it could not reach the target repo. The spawner turned that into
    work order 58e21003, "Fix architectural violations flagged by correctness grader",
    whose single task read "Fix N/A: independent review unverifiable — no diff provided
    in N/A". The reviewer's INABILITY to review was laundered into scheduled work.
    """
    unlocatable = [
        {"rule": "N/A", "file": "N/A", "detail": "independent review unverifiable — no diff"},
        {"rule": "", "file": None, "detail": "could not read the repo"},
    ]
    assert (
        _violations_to_gaps(unlocatable, [], []) == []
    ), "a grader reporting it could not judge must not create work"


def test_a_locatable_violation_still_becomes_work():
    """The converse — this filter must not swallow real findings."""
    real = [{"rule": "Rule 3: business_* writes", "file": "core/x.py", "detail": "ad-hoc write"}]
    gaps = _violations_to_gaps(real, [], [])
    assert len(gaps) == 1
    assert gaps[0]["tasks"][0]["title"] == "Fix Rule 3: business_* writes in core/x.py"


def test_a_partially_locatable_violation_is_kept():
    """A rule with no file, or a file with no rule, still points somewhere. Only BOTH
    missing means the grader could not judge."""
    assert _violations_to_gaps([{"rule": "SECURITY", "file": "N/A", "detail": "d"}], [], [])
    assert _violations_to_gaps([{"rule": "", "file": "core/y.py", "detail": "d"}], [], [])


def test_a_passing_verdicts_advisory_gap_does_not_block_the_close_it_approved(db):
    """Caught by an EXISTING test, not by me: the first cut attached tasks whenever the
    reviewed work order was open, so a PASSING verify carrying a warning-severity gap
    would have added blocking tasks to the work order it had just certified — the
    review's own approval could not then be acted on. Attaching is for work the verdict
    says is NOT done."""
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")

    result = _insert_gap_work_orders(
        conn,
        gaps=[
            {
                "title": "An advisory note about finished work",
                "description": "d",
                "work_order_type": "documentation",
                "tasks": [
                    {
                        "title": "Consider documenting this",
                        "description": "",
                        "acceptance_criteria": "TEST-CHECK: tests/unit/test_gap_fanout.py::test_placeholder",
                    }
                ],
            }
        ],
        project_id=project_id,
        milestone_id=None,
        reviewed_work_order_id=reviewed,
        reviewed_wo_title="reviewed",
        reviewed_wo_sequence=1,
        reviewed_wo_incomplete=False,  # the verdict PASSED
    )
    conn.commit()

    assert not result[0].get(
        "attached_to_reviewed"
    ), "a passing verdict must not add blocking tasks"
    assert result[0]["work_order_id"] != reviewed
    blocking = conn.execute(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id=? AND status='pending'",
        (reviewed,),
    ).fetchone()[0]
    assert blocking == 0, "the certified work order stays closable"
    conn.close()


# ── The attach loop is bounded, and the bound is visible ──────────────────────


def _attach(conn, project_id, reviewed, gap_title, task_title):
    return _insert_gap_work_orders(
        conn,
        gaps=[
            {
                "title": gap_title,
                "description": "d",
                "work_order_type": "cleanup",
                "tasks": [
                    {
                        "title": task_title,
                        "description": "",
                        "acceptance_criteria": "TEST-CHECK: tests/unit/test_gap_fanout.py::test_placeholder",
                    }
                ],
            }
        ],
        project_id=project_id,
        milestone_id=None,
        reviewed_work_order_id=reviewed,
        reviewed_wo_title="reviewed",
        reviewed_wo_sequence=1,
        reviewed_wo_incomplete=True,
    )


def test_attached_tasks_carry_their_gap_key(db):
    """Rounds have to be countable, and title dedup cannot count them: it stops the SAME
    finding repeating and says nothing about a NEW finding each round. The key rides the
    task so the loop can be measured."""
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")
    _attach(conn, project_id, reviewed, "Finding one", "Do thing one")
    conn.commit()

    desc = conn.execute(
        "SELECT description FROM business_tasks WHERE work_order_id=? AND title=?",
        (reviewed, "Do thing one"),
    ).fetchone()[0]
    assert "[gap-attached: " in desc, f"the attached task must carry its gap key; got {desc!r}"
    assert reviewed in desc or "::" in desc
    conn.close()


def test_a_first_attachment_raises_no_pressure_warning(db):
    """A work order absorbing its own first finding is normal. Warning on it would make
    the signal noise, which is the failure mode this whole work order is about."""
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")
    result = _attach(conn, project_id, reviewed, "Finding one", "Do thing one")
    conn.commit()
    assert "attachment_pressure" not in result[0]
    conn.close()


def test_repeated_attachment_rounds_are_counted_and_surfaced(db):
    """THE TRADEOFF THIS BOUNDS. Attaching makes a failing verdict block the close via
    tasks_done -- honest, because the work order genuinely is not done. But
    verify -> attach -> fix -> verify -> attach a NEW finding is the original complaint
    ("something else always gets surfaced") wearing a blocking face instead of an
    inflating one.

    Attaching still happens; the growth stops being silent, and the honest exit is
    named.
    """
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")

    results = []
    for i in range(_ATTACH_ROUNDS_BEFORE_PRESSURE):
        results.append(_attach(conn, project_id, reviewed, f"Finding {i}", f"Do thing {i}"))
        conn.commit()

    early = [r[0] for r in results[:-1]]
    assert all("attachment_pressure" not in r for r in early), "quiet below the bound"

    final = results[-1][0]
    assert (
        "attachment_pressure" in final
    ), f"round {_ATTACH_ROUNDS_BEFORE_PRESSURE} must surface the loop; got {final}"
    message = final["attachment_pressure"]
    assert str(_ATTACH_ROUNDS_BEFORE_PRESSURE) in message, "name how many rounds"
    assert "carry" in message.lower(), "and name the honest exit"

    # Attaching CONTINUES -- this bounds visibility, it does not block the work.
    assert final["tasks_added"] == 1
    total = conn.execute(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id=?", (reviewed,)
    ).fetchone()[0]
    assert total == _ATTACH_ROUNDS_BEFORE_PRESSURE
    conn.close()


def test_the_same_finding_repeating_does_not_count_as_a_new_round(db):
    """Pressure must measure DISTINCT findings. Re-running verify on an unchanged work
    order re-reports the same gap; counting that as escalation would fire the warning on
    a work order nobody added anything to."""
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")
    for _ in range(_ATTACH_ROUNDS_BEFORE_PRESSURE + 2):
        result = _attach(conn, project_id, reviewed, "One finding", "Do the one thing")
        conn.commit()
    assert "attachment_pressure" not in result[0], "one finding re-reported is not N rounds"
    total = conn.execute(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id=?", (reviewed,)
    ).fetchone()[0]
    assert total == 1, "and it stays one task"
    conn.close()


def test_the_verdict_carries_the_pressure_signal():
    """A bound nobody can see is the same defect as no bound. verify_main must compute it
    unconditionally and record it, or this is a value with no reader -- the exact shape
    this milestone keeps finding."""
    import inspect

    from core.work_orders import verify_main

    # deterministic-first: structural assertion -- driving verify_work_order needs four
    # grader subprocesses, a live authority and a git history; the wiring is what is
    # under test.
    src = inspect.getsource(verify_main)
    assert "attachment_pressure = _pressure[0] if _pressure else None" in src
    assert '"attachment_pressure": attachment_pressure,' in src, "it must ride the verdict"


def test_the_verify_cli_says_attached_not_created(db):
    """The reviewer caught this on my own code: after gap-as-task the CLI still printed
    "Gap work orders created (N)" and listed ids for gaps that were ATTACHED, naming work
    orders that were never created and hiding where the work actually went."""
    import inspect

    from interfaces.cli.commands import work_order_query

    # deterministic-first: structural assertion — the print path needs a completed verify
    # with four grader subprocesses; the branch selection is what is under test.
    src = inspect.getsource(work_order_query)
    assert "Gaps added as tasks on this work order" in src
    assert "attached_to_reviewed" in src, "the two cases must be distinguished"
    assert "ATTACHMENT PRESSURE" in src, "the bound must reach the operator"


def test_the_pressure_signal_reaches_close_through_the_shared_reader(db):
    """A bound nobody can see is not a bound. Close reads it via verdict_state — the same
    reader the merge check uses — rather than a second implementation that could
    disagree."""
    from core.gates.merge_readiness import work_order_attachment_pressure
    from core.work_orders.artifacts import set_wo_artifact

    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    wo = _reviewed_wo(conn, project_id, status="in_progress")
    conn.commit()
    conn.close()

    assert work_order_attachment_pressure(wo, db_path=db) is None, "silent with no verdict"

    set_wo_artifact(
        wo,
        "review_verdict",
        json.dumps({"passed": False, "attachment_pressure": "absorbed gaps on 3 reviews"}),
        db_path=db,
        generator="ds work-order verify",
        project_root=Path("."),
    )
    assert work_order_attachment_pressure(wo, db_path=db) == "absorbed gaps on 3 reviews"


# ── Adversarial: the four worst cases the falsification analyst found in this diff ──
#
# All four were REAL defects in code written the same night, and two were severe. The
# analyst read the diff; running the suite would not have found any of them.


def test_an_attached_task_emits_a_canonical_event_so_it_survives_a_rebuild(db, monkeypatch):
    """partial_failure. business_tasks is a PROJECTION:
    TaskProjection.target_tables == ["business_tasks"], and the framework's default
    pre_rebuild does `DELETE FROM business_tasks` before replaying canonical events.

    _attach_gap_tasks wrote rows DIRECTLY with no event, so every attached gap task would
    have been permanently deleted by the next projection rebuild — silently taking the
    reviewed work order's remaining work with it. Normal task creation has always emitted
    task.created (mutations.py); I copied the sibling-spawn INSERT instead.
    """
    emitted: list[dict] = []

    import spool.writer as _writer

    monkeypatch.setattr(
        # THE STUB MUST HAVE THE REAL WRITER'S CONTRACT. `spool.writer.write_event`
        # takes a DICT; this stub read `envelope.event_type`, so it only accepted the
        # envelope OBJECT -- the one shape the real writer rejects with TypeError. The
        # test therefore passed for as long as production was broken, and went red the
        # moment production was fixed. A stub whose contract differs from the thing it
        # replaces certifies the caller against a writer that does not exist.
        _writer,
        "write_event",
        lambda envelope: emitted.append({"type": envelope["event_type"]}),
    )

    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")
    _attach(conn, project_id, reviewed, "A finding", "Do the thing")
    conn.commit()

    assert any(
        e["type"] == "task.created" for e in emitted
    ), f"an attached task must emit task.created or a rebuild deletes it; got {emitted}"
    conn.close()


def test_a_task_whose_event_could_not_be_emitted_says_it_is_rebuild_fragile(db, monkeypatch):
    """The converse: if the spool cannot be written, the row is still created (losing the
    task would be worse) but must not LOOK durable."""
    import spool.writer as _writer

    def _boom(_envelope):
        raise OSError("spool unwritable")

    monkeypatch.setattr(_writer, "write_event", _boom)

    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")
    _attach(conn, project_id, reviewed, "A finding", "Do the thing")
    conn.commit()

    desc = conn.execute(
        "SELECT description FROM business_tasks WHERE work_order_id=? AND title=?",
        (reviewed, "Do the thing"),
    ).fetchone()[0]
    assert "will not survive a projection rebuild" in desc, desc
    conn.close()


def test_the_real_unreviewable_value_does_not_become_work():
    """malformed_input, and the sharpest miss of the night. The first filter matched
    sentinels EXACTLY. The live grader writes the sentinel as the start of a SENTENCE —
    the stored value was rule="N/A: independent review unverifiable - no diff provided",
    file="N/A" — so it passed and the nonsense work order stayed reachable.

    Driven against that exact stored value, the old filter reproduced work order
    58e21003's task title verbatim: "Fix N/A: independent review unverifiable - no diff
    provided in N/A". My own test had used rule="N/A", a simplification I invented, which
    is precisely the derive-the-fixture-from-the-real-artifact rule I had been enforcing
    on everyone else.
    """
    real = {
        "rule": "N/A: independent review unverifiable - no diff provided",
        "file": "N/A",
        "detail": "The review input contained no git diff or code content",
    }
    assert (
        _violations_to_gaps([real], [], []) == []
    ), "the grader reporting its own inability must not become scheduled work"

    for rule, file in [
        ("unknown - could not read the repo", "none"),
        ("", None),
        ("N/A", "N/A"),
    ]:
        assert _violations_to_gaps([{"rule": rule, "file": file}], [], []) == []


def test_a_locatable_violation_survives_the_stricter_filter():
    """The filter must not swallow real findings — a rule name, a path, or either alone."""
    for rule, file in [
        ("Rule 3: business_* writes", "core/x.py"),
        ("SECURITY", "N/A"),
        ("", "core/y.py"),
        ("N/A", "core\\gates\\z.py"),
    ]:
        assert _violations_to_gaps(
            [{"rule": rule, "file": file, "detail": "d"}], [], []
        ), f"real finding dropped: rule={rule!r} file={file!r}"


def test_a_closed_project_wide_tracker_does_not_swallow_a_new_occurrence(db):
    """empty_absent_state. Once a category is project-wide the lookup matches ANY status,
    so as soon as its single tracking work order was CLOSED every future gap of that class
    took the respawn_suppressed branch — tasks inserted nowhere, finding silently lost.

    Before the project-wide key existed the reviewed-WO id kept keys distinct and a new
    occurrence always spawned; making the class dedup project-wide opened the hole. A
    resolution is only true for the instance that closed it.
    """
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)

    first = _spawn(conn, project_id, _reviewed_wo(conn, project_id), _ADVERSARIAL)
    conn.commit()
    tracker = first[0]["work_order_id"]
    conn.execute(
        "UPDATE business_work_orders SET status='closed' WHERE work_order_id=?", (tracker,)
    )
    conn.commit()
    assert _open_count(conn, _ADVERSARIAL) == 0, "precondition: the only tracker is closed"

    again = _spawn(conn, project_id, _reviewed_wo(conn, project_id), _ADVERSARIAL)
    conn.commit()

    assert not again[0].get("respawn_suppressed"), "a new occurrence must not be swallowed"
    assert _open_count(conn, _ADVERSARIAL) == 1, "a fresh tracker exists for the new finding"
    conn.close()


def test_a_closed_work_order_specific_finding_is_still_suppressed(db):
    """The half of the respawn cap that must survive: THIS work order's finding was
    resolved and closed, so re-reporting it is not new information."""
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id)
    title = "A finding specific to one work order"
    first = _spawn(conn, project_id, reviewed, title)
    conn.commit()
    conn.execute(
        "UPDATE business_work_orders SET status='closed' WHERE work_order_id=?",
        (first[0]["work_order_id"],),
    )
    conn.commit()

    again = _spawn(conn, project_id, reviewed, title)
    assert again[0].get("respawn_suppressed") is True
    conn.close()


# ── The drain, repeatable ─────────────────────────────────────────────────────


def test_the_drain_previews_before_it_changes_anything(db):
    """The first drain was a one-off script run by hand. A destructive maintenance action
    should be previewable, and re-runnable when the next class fans out before the
    backstop trips."""
    from core.work_orders.verify_gaps import drain_fanned_out_categories

    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    # Two open spawns of one category, as a pre-backstop fan-out would leave them.
    for _ in range(2):
        _spawn(conn, project_id, _reviewed_wo(conn, project_id), "Some fanned out class")
    conn.commit()
    before = _open_count(conn, "Some fanned out class")
    assert before == 2, f"precondition: two open spawns, got {before}"

    preview = drain_fanned_out_categories(conn, project_id, apply=False)
    assert preview["applied"] is False
    assert preview["categories_fanned_out"] == 1
    assert preview["would_cancel"] == 1
    assert _open_count(conn, "Some fanned out class") == 2, "preview must change nothing"

    applied = drain_fanned_out_categories(conn, project_id, apply=True)
    conn.commit()
    assert applied["applied"] is True
    assert applied["cancelled"] == 1
    assert _open_count(conn, "Some fanned out class") == 1, "collapsed to the earliest"
    conn.close()


def test_the_drain_is_idempotent_and_records_why(db):
    """Re-running must be safe, and a cancelled duplicate must say what absorbed it —
    a consolidation nobody can trace is indistinguishable from lost work."""
    from core.work_orders.verify_gaps import drain_fanned_out_categories

    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    for _ in range(3):
        _spawn(conn, project_id, _reviewed_wo(conn, project_id), "Another fanned out class")
    conn.commit()

    drain_fanned_out_categories(conn, project_id, apply=True)
    conn.commit()
    second = drain_fanned_out_categories(conn, project_id, apply=True)
    conn.commit()
    assert second["categories_fanned_out"] == 0, "nothing left to drain"

    row = conn.execute(
        "SELECT description FROM business_work_orders"
        " WHERE title='Another fanned out class' AND status='cancelled' LIMIT 1"
    ).fetchone()
    assert row and "[DRAINED" in row[0]
    assert "consolidated into" in row[0]
    conn.close()


# -- The drain is reachable from the CLI ---------------------------------------


def test_the_drain_has_an_operator_reachable_call_site():
    """The reachability gate caught this on the push, not in review.

    drain_fanned_out_categories was written as "the repeatable replacement for a one-off
    script" and shipped with its only callers in this very file. The PR body called it
    repeatable; nothing could invoke it. The gate added in this same milestone printed:
    "a mechanism with no call site cannot do the thing it was built to do."

    This test pins the call site rather than the gate, because the gate only looks at
    ADDED code -- once the function stops being new, deleting its caller would sail
    straight through.
    """
    import argparse

    from interfaces.cli.commands.work_order_dispatch import register

    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="command"))
    parsed = parser.parse_args(["work-order", "drain-gaps", "some-project-id"])

    assert parsed.work_order_command == "drain-gaps"
    assert parsed.project_id == "some-project-id"
    assert parsed.apply is False, "preview must be the default for a destructive action"

    parsed = parser.parse_args(["work-order", "drain-gaps", "p", "--apply"])
    assert parsed.apply is True

    source = Path("interfaces/cli/commands/work_order_dispatch.py").read_text(encoding="utf-8")
    assert "_work_order_drain_gaps(" in source, "parsed but never dispatched is still unreachable"


def test_the_verify_help_no_longer_promises_only_new_work_orders():
    """The help text said "gaps become new work orders" -- true before this milestone and
    false after it, since a gap on an OPEN work order becomes a task on that work order.
    Stale help is how an operator learns the wrong model of their own tool."""
    source = Path("interfaces/cli/commands/work_order_dispatch.py").read_text(encoding="utf-8")
    verify_block = source.split('"verify",', 1)[1][:400]
    assert "gaps become new work orders" not in verify_block
    assert "become tasks on this work" in verify_block


# -- A task title names the defect, not the rule that caught it -----------------


# Copied verbatim from what the grader stored on work order 82bd56f2. The old template
# turned each of these into "Fix <the whole rule name> in <file>".
_REAL_FINDINGS = [
    {
        "rule": "Rule 6: NO DEAD CODE (a mechanism that cannot be invoked by the surface "
        "it was built for)",
        "file": "core/work_orders/verify_main.py",
        "detail": "verify passes `project_root=_search_root` (which is "
        "`_project_roots.primary`, i.e. one of the repositories) instead of the project's "
        "declared path, so for a multi-root project a `.ds-review-rules.md` at the "
        "declared container root is never read.",
    },
    {
        "rule": "Rule 1: TEST COVERAGE FOR CHANGED BEHAVIOUR (a test that cannot fail is "
        "not coverage)",
        "file": "core/work_orders/verify_main.py",
        "detail": "Every new test drives `resolve_review_rules` directly. None asserts "
        "anything about the value returned by `verify_work_order()`.",
    },
]


def test_a_violation_title_names_the_defect_not_the_rule():
    """MEASURED on real grader output. Five findings on one close were titled with the
    rule NAME, e.g. "Fix Rule 6: NO DEAD CODE (a mechanism that cannot be invoked by the
    surface it was built for) in core/work_orders/verify_main.py".

    Every one of those findings was correct -- one of them identified that the project tier
    of folder > project > baseline was unreachable in production. The label made a severe
    finding indistinguishable from noise in the only view an operator triages by.
    """
    for finding in _REAL_FINDINGS:
        title = _violation_task_title(finding)

        assert not title.startswith("Fix Rule"), f"still titled by rule name: {title}"
        assert "NO DEAD CODE" not in title, "the rule's descriptive clause must not lead"
        assert "a test that cannot fail is not coverage" not in title
        # It must say something about the ACTUAL defect.
        assert (
            title.split()[0] in finding["detail"]
        ), f"the title must lead with the finding, got {title!r}"
        assert len(title) <= 96, f"a title an operator scans must stay short: {len(title)}"


def test_the_rule_and_file_survive_in_the_description():
    """Moving the rule out of the title must not lose it. Length is useful in a
    description and harmful in a title -- that is the whole distinction."""
    gaps = _violations_to_gaps([_REAL_FINDINGS[0]], [], [])
    assert gaps, "a locatable violation must still produce a gap"
    task = gaps[0]["tasks"][0]
    assert "NO DEAD CODE" in task["description"], "the rule must be recorded somewhere"
    assert "core/work_orders/verify_main.py" in task["description"]


def test_a_short_rule_name_keeps_the_informative_old_title():
    """A SHORT rule name IS the informative part. "Fix Rule 3: business_* writes in
    core/x.py" names exactly what to look at; leading with the detail ("ad-hoc write") is
    strictly vaguer.

    An existing test objected when this change first led with detail unconditionally, and
    it was right. The defect was never rule names in titles -- it was DESCRIBED standards
    used as names, so the threshold is on length and the short case is untouched.
    """
    title = _violation_task_title(
        {"rule": "Rule 3: business_* writes", "file": "core/x.py", "detail": "ad-hoc write"}
    )
    assert title == "Fix Rule 3: business_* writes in core/x.py", title


def test_a_long_rule_with_no_detail_still_yields_a_bounded_title():
    """The awkward corner: a described standard AND no detail. There is nothing good to
    lead with, so it must still produce something short rather than a paragraph."""
    title = _violation_task_title(
        {
            "rule": "Rule 6: NO DEAD CODE (a mechanism that cannot be invoked by the "
            "surface it was built for)",
            "file": "core/y.py",
            "detail": "",
        }
    )
    assert 0 < len(title) <= 96, f"unbounded title: {len(title)}"
    assert "core/y.py" in title, "with no detail, the file is the only locator left"


def test_a_long_single_sentence_detail_is_truncated_not_dropped():
    """A grader that writes one very long sentence must still yield a usable title rather
    than an empty one or a paragraph."""
    # The rule must be LONG, or the short-rule path takes over and the detail is never
    # reached. My first version used "SOME RULE: x" (12 chars) and asserted a detail-led
    # title -- a fixture that could not exercise the branch it was written for. Third time
    # this session a fixture failed to satisfy its own precondition.
    long_rule = "CONCURRENCY AND RESOURCE SAFETY (shared state mutated without synchronisation)"
    assert len(long_rule) > 48, "precondition: long enough to take the detail-led path"
    long_detail = "the same problem " * 40
    title = _violation_task_title({"rule": long_rule, "file": "core/y.py", "detail": long_detail})
    assert 0 < len(title) <= 96
    assert title.startswith("the same problem")


def test_an_attached_task_actually_survives_a_projection_rebuild(db, monkeypatch):
    """THE PROPERTY, DRIVEN RATHER THAN INFERRED.

    Asserting "a task.created event was emitted" is weaker than the task's own wording. An
    event with a missing task_id, or the work_order_id in the payload instead of the trace,
    satisfies that assertion and still vanishes on rebuild -- which is the precise
    data-loss path this task exists to close.

    So: attach a gap task, do what pre_rebuild does (DELETE FROM business_tasks), replay
    the captured event through the real TaskProjection, and require the row back.
    """
    from core.projections.task_projection import TaskProjection

    captured: list[dict] = []

    import spool.writer as _writer

    def _capture(envelope):
        # Mirror the INGESTOR's mapping, not a convenient subset. The envelope carries
        # `timestamp`; the canonical row and the projection read `event_timestamp`. My
        # first capture omitted it and the replay raised KeyError -- a defect in the
        # fixture, not the code, and exactly the derive-from-the-real-artifact rule this
        # suite keeps relearning.
        # A DICT, because that is what `spool.writer.write_event` takes. This read
        # `getattr(envelope, ...)`, which silently yields None for a mapping -- so every
        # captured event had event_type None, nothing matched task.created, and the
        # assertion below could only pass while production passed an OBJECT the real
        # writer rejects. Three stubs in this file shared that wrong contract.
        captured.append(
            {
                "event_id": envelope.get("event_id") or str(uuid.uuid4()),
                "event_type": envelope["event_type"],
                "event_timestamp": envelope.get("timestamp"),
                "schema_version": envelope.get("schema_version", 1),
                "payload": envelope.get("payload") or {},
                "trace": envelope.get("trace") or {},
            }
        )

    monkeypatch.setattr(_writer, "write_event", _capture)

    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")
    _attach(conn, project_id, reviewed, "A finding", "Do the thing")
    conn.commit()

    before = conn.execute(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id=? AND title=?",
        (reviewed, "Do the thing"),
    ).fetchone()[0]
    assert before == 1, "precondition: the attach wrote the row"

    task_events = [e for e in captured if e["event_type"] == "task.created"]
    assert task_events, f"nothing to replay -- no task.created captured: {captured}"

    # What pre_rebuild does, verbatim: TaskProjection.target_tables == ["business_tasks"].
    assert TaskProjection.target_tables == ["business_tasks"]
    conn.execute("DELETE FROM business_tasks")
    conn.commit()
    assert (
        conn.execute("SELECT COUNT(*) FROM business_tasks").fetchone()[0] == 0
    ), "precondition: the rebuild truncated the projection"

    projection = TaskProjection()
    for event in task_events:
        try:
            projection.handle(event, conn)
        except Exception as exc:  # a replay that raises loses the row just as surely
            raise AssertionError(
                f"replaying the emitted task.created raised {type(exc).__name__}: {exc} -- "
                f"the event cannot reconstruct the row, so the attach is not durable"
            ) from exc
    conn.commit()

    after = conn.execute(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id=? AND title=?",
        (reviewed, "Do the thing"),
    ).fetchone()[0]
    conn.close()

    assert after == 1, (
        "the attached task did NOT survive the rebuild. The event was emitted but could "
        "not reconstruct the row, which is the data-loss path this task exists to close."
    )


def test_a_gap_already_attached_is_not_attached_again(db, monkeypatch):
    """WO 80c0e61b task 3 — REGISTERED ON A PREMISE THAT TURNED OUT TO BE FALSE, and this
    test is what settles it rather than a second dedupe nobody needed.

    I registered the task believing repeated reviews re-attached the same findings, because
    work order 1db6de49 grew 9 -> 29 -> 66 tasks across six review rounds. Measured on the
    live authority afterwards: **71 tasks, 71 distinct titles, 0 repeated.** Nothing was
    ever re-attached. Every one was a genuinely new finding, because each round graded a
    commit range containing four other work orders' commits — the defect task 1 of this
    work order fixes.

    So the dedupe was never missing. What was missing is a test proving it, which is why
    the wrong premise survived long enough to become a task. Building a second mechanism
    here would have been duplication justified by a number I had not looked into.
    """
    emitted: list[dict] = []

    import spool.writer as _writer

    monkeypatch.setattr(
        # THE STUB MUST HAVE THE REAL WRITER'S CONTRACT. `spool.writer.write_event`
        # takes a DICT; this stub read `envelope.event_type`, so it only accepted the
        # envelope OBJECT -- the one shape the real writer rejects with TypeError. The
        # test therefore passed for as long as production was broken, and went red the
        # moment production was fixed. A stub whose contract differs from the thing it
        # replaces certifies the caller against a writer that does not exist.
        _writer,
        "write_event",
        lambda envelope: emitted.append({"type": envelope["event_type"]}),
    )

    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")

    first = _attach(conn, project_id, reviewed, "A finding", "Do the thing")
    second = _attach(conn, project_id, reviewed, "A finding", "Do the thing")
    conn.commit()

    added = lambda r: sum(x.get("tasks_added", 0) for x in r)  # noqa: E731
    assert added(first) == 1, f"the first attach added {added(first)}"
    assert added(second) == 0, "the same finding was attached twice on a re-review"

    rows = conn.execute(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id=? AND title=?",
        (reviewed, "Do the thing"),
    ).fetchone()[0]
    assert rows == 1, f"{rows} copies of one finding"
    conn.close()


def test_a_carried_away_task_still_blocks_its_finding_from_returning(db, monkeypatch):
    """Carrying a gap task to another work order sets its row to 'deleted' on this one. The
    dedupe reads every title regardless of status, so the finding does not come back on the
    next review — which is what makes carry-over a durable answer rather than a delay."""
    import spool.writer as _writer

    monkeypatch.setattr(_writer, "write_event", lambda envelope: None)

    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")
    _attach(conn, project_id, reviewed, "A finding", "Do the thing")
    conn.execute(
        "UPDATE business_tasks SET status='deleted' WHERE work_order_id=? AND title=?",
        (reviewed, "Do the thing"),
    )
    conn.commit()

    again = _attach(conn, project_id, reviewed, "A finding", "Do the thing")
    assert (
        sum(x.get("tasks_added", 0) for x in again) == 0
    ), "a carried-away finding was re-attached, so carrying it only delayed it"
    conn.close()


def _attach_without_criterion(conn, project_id, reviewed, gap_title, task_title):
    """The same spawn path, with the criterion a grader actually omits."""
    return _insert_gap_work_orders(
        conn,
        gaps=[
            {
                "title": gap_title,
                "description": "d",
                "work_order_type": "cleanup",
                "tasks": [{"title": task_title, "description": ""}],
            }
        ],
        project_id=project_id,
        milestone_id=None,
        reviewed_work_order_id=reviewed,
        reviewed_wo_title="reviewed",
        reviewed_wo_sequence=1,
        reviewed_wo_incomplete=True,
    )


def test_a_criterion_less_finding_is_refused_and_returned(db):
    """THE STUB FACTORY, CLOSED — and the finding still survives its own refusal.

    `_attach_gap_tasks` wrote every auto-attached task with `acceptance_criteria: None`.
    Measured on the live authority before this changed: 1766 of 3278 tasks (53%) carried no
    criterion, and 0 of 87 gap tasks across 41 stored verdicts carried one — so this path
    produced most of them, and a grader emits nothing this rule would admit.

    BOTH HALVES ARE ASSERTED, and the second is the one that matters. Refusing the task is
    easy; refusing it and dropping the finding would be worse than filing the stub, because
    a stub is at least visible as work. So the refusal must come back naming the check and
    the reason.
    """
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")

    before = conn.execute(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id = ?", (reviewed,)
    ).fetchone()[0]

    spawned = _attach_without_criterion(conn, project_id, reviewed, "A finding", "Do the thing")
    conn.commit()

    after = conn.execute(
        "SELECT COUNT(*) FROM business_tasks WHERE work_order_id = ?", (reviewed,)
    ).fetchone()[0]
    assert after == before, "a task nobody can check must not be filed"

    unfiled = [f for s in spawned for f in (s.get("unfiled_findings") or [])]
    assert len(unfiled) == 1, f"the finding must survive its refusal; got {spawned}"
    assert unfiled[0]["title"] == "Do the thing"
    assert unfiled[0]["refusals"][0]["check"] == "a-criterion-nobody-can-run"
    assert (
        "TEST-CHECK" in unfiled[0]["refusals"][0]["reason"]
    ), "a refusal that does not say what would have been admitted is a wall, not a review"


def test_a_finding_with_a_criterion_is_still_filed(db):
    """The other direction. Without it, an implementation that refused EVERYTHING would
    satisfy the test above, and the review surface would quietly file nothing at all."""
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    reviewed = _reviewed_wo(conn, project_id, status="in_progress")

    spawned = _attach(conn, project_id, reviewed, "A finding", "Do the thing")
    conn.commit()

    rows = conn.execute(
        "SELECT title, acceptance_criteria FROM business_tasks WHERE work_order_id = ?",
        (reviewed,),
    ).fetchall()
    assert [r[0] for r in rows] == ["Do the thing"], rows
    assert "TEST-CHECK" in (
        rows[0][1] or ""
    ), "the criterion must be PERSISTED, not merely accepted -- it was hardcoded to None"
    assert not [f for s in spawned for f in (s.get("unfiled_findings") or [])]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "KNOWN DEFECT, WO 6935afa5. Reordering to write-then-emit narrowed the window but"
        " did not close it: the emission escapes the caller's transaction entirely, so a"
        " rollback still orphans the event. The real fix is to defer emission until after"
        " the caller commits -- collect the envelopes and emit post-commit -- which the"
        " function cannot do while it only receives an open connection. strict=True so"
        " this turns red the day it is fixed and someone deletes the marker."
    ),
)
def test_a_rollback_after_emission_leaves_no_phantom_row(db, monkeypatch):
    """An event with no row is worse than a row with no event.

    Every emission site in this module used to emit BEFORE its write. A rollback or crash
    after emission then left a canonical event describing a row that was never created,
    and a later rebuild MATERIALISED it -- a work order nobody filed, appearing in the
    authority as though someone had. Invisible, and wrong in the direction nothing
    detects.

    Write-then-emit fails the other way round: a row with no event, which is exactly what
    `event-backed-write` reports and what a rebuild simply drops. This drives the rollback
    directly and requires that nothing was emitted for work the transaction threw away.
    """
    from core.work_orders.verify_gaps import drain_fanned_out_categories

    emitted: list[dict] = []
    import spool.writer as _spool_writer

    def _capture(envelope, *a, **k):
        assert isinstance(envelope, dict), type(envelope).__name__
        emitted.append(envelope)

    monkeypatch.setattr(_spool_writer, "write_event", _capture)

    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    for _ in range(2):
        _spawn(conn, project_id, _reviewed_wo(conn, project_id), "Some fanned out class")
    conn.commit()
    emitted.clear()

    # The drain runs inside the caller's transaction, and the caller rolls it back.
    drain_fanned_out_categories(conn, project_id, apply=True)
    conn.rollback()

    cancelled = conn.execute(
        "SELECT COUNT(*) FROM business_work_orders WHERE status = 'cancelled'"
    ).fetchone()[0]
    conn.close()

    assert cancelled == 0, "precondition: the rollback must have undone the status write"
    phantom = [e for e in emitted if e.get("event_type") == "work_order.cancelled"]
    assert not phantom, (
        f"{len(phantom)} cancellation event(s) survived a rolled-back drain. A replay "
        "would apply them to rows the transaction never changed, so the authority would "
        "report work as abandoned that is still open."
    )


# ── WO 82f608ca: a reviewer must not file a claim nobody can check ─────────────


def test_an_attached_gap_carries_a_criterion_or_a_declared_reason():
    """Both gap paths must put the criterion in the ROW, not only in the event.

    `_attach_gap_tasks` has always carried `acceptance_criteria` in its INSERT column
    list. Its sibling `_insert_gap_work_orders` omitted it while its event payload three
    lines above carried it, so every task spawned onto a sibling work order landed NULL.
    The same two functions had already diverged twice on event emission.

    Read from the SQL rather than driven, deliberately: the property is that the column is
    present in the statement at all, which no amount of running the function can show when
    the caller happens to pass None.
    """
    import re

    source = (_REPO_ROOT / "core/work_orders/verify_gaps.py").read_text(encoding="utf-8")
    starts = [m.start() for m in re.finditer(r"INSERT INTO business_tasks", source)]
    inserts = [source[begin:][:400] for begin in starts]
    assert len(inserts) >= 2, (
        f"expected both gap paths to insert tasks, found {len(inserts)} INSERT(s) -- the "
        "fixture is wrong, or a path was removed"
    )
    for stmt in inserts:
        columns = stmt[: stmt.index("VALUES")] if "VALUES" in stmt else stmt
        assert "acceptance_criteria" in columns, (
            "a gap-task INSERT omits acceptance_criteria from its column list, so the "
            "criterion the event carries never reaches the row a reviewer reads:\n"
            f"{stmt[:240]}"
        )


def test_a_review_run_does_not_raise_the_uncheckable_count():
    """The reviewer must not breach a ceiling only a person can lower.

    task-criteria-baseline is blocking and counts tasks with no criterion and no declared
    reason. Because every verify run attached several, the count rose on review activity
    alone until a push was refused for work no author chose to do -- measured 2026-09-11
    at 1776 against a ceiling of 1767, all nine new offenders attached in one session.

    Held on the PROPERTY rather than the live number: a task written by the gap paths
    carries a criterion, so a review cannot manufacture an uncheckable row.
    """
    from core.work_orders.admission import admit_task

    refused = admit_task(
        title="A finding with nothing to check",
        acceptance_criteria=None,
        why=None,
        work_order_description="Module boundary: core/work_orders.",
        existing_titles=set(),
        target_paths=[],
    )
    assert not refused["admitted"], (
        "admission let through a task with neither a criterion nor a declared reason, "
        "which is exactly what the blocking ceiling counts"
    )
    assert any(
        "no executable criterion" in r.get("reason", "") for r in refused["refusals"]
    ), refused["refusals"]

    admitted = admit_task(
        title="A finding with a check",
        acceptance_criteria="TEST-CHECK: tests/unit/test_gap_fanout.py::test_a_review_run_does_not_raise_the_uncheckable_count",
        why=None,
        work_order_description="Module boundary: core/work_orders.",
        existing_titles=set(),
        target_paths=[],
    )
    assert admitted["admitted"], (
        f"a task carrying a real criterion was refused, which would push reviewers back "
        f"toward filing nothing: {admitted['refusals']}"
    )


def test_a_gap_run_leaves_the_uncheckable_count_unmoved(db):
    """A REVIEW RUN MUST NOT RAISE THE BLOCKING CEILING, measured before and after.

    THE BODY THIS REPLACES WAS THE DEFECT IT NAMED. It called `compose_declared_reason`
    and `admit_task` directly and never ran a gap path or measured a count -- a recorded
    acceptance criterion that exits 0 without exercising the thing its own name claims,
    which is false-green in the same direction this work order was opened against. Its own
    docstring said it was "driven through the composer and the check rather than asserted
    about admit_task in isolation", and calling the check in isolation is exactly what it
    did. Found on a later review round, not by the suite.

    Now both gap paths run against a real temp authority with every task shape a reviewer
    can supply -- a criterion, a declared reason, and neither -- and
    `task_criteria_baseline.measure()` is taken before and after. The count that must not
    move is the one the blocking gate reads, so a review filing findings cannot refuse an
    author's push for work the author never chose to do.
    """
    from core.work_orders.task_criteria_measure import measure
    from core.work_orders.verify_gaps import _attach_gap_tasks, _insert_gap_work_orders

    conn = sqlite3.connect(str(db))
    try:
        project_id = _project(conn)
        reviewed = _reviewed_wo(conn, project_id, status="in_progress")
        conn.commit()
    finally:
        conn.close()

    before = measure(db)["uncheckable"]
    assert before is not None, "the count could not be taken, so before/after proves nothing"

    shapes = [
        {
            "title": "has a criterion",
            "description": "checkable",
            "acceptance_criteria": (
                "TEST-CHECK: tests/unit/test_gap_fanout.py"
                "::test_a_gap_run_leaves_the_uncheckable_count_unmoved"
            ),
        },
        {
            "title": "has a declared reason",
            "description": "judgment",
            "why": "no check settles an architecture decision; the deliverable is the record",
        },
        {"title": "has neither", "description": "a stub by any other name"},
    ]

    conn = sqlite3.connect(str(db))
    try:
        _insert_gap_work_orders(
            conn,
            gaps=[
                {
                    "title": "spawned gap",
                    "description": "raised by review",
                    "category": "durability",
                    "type": "infrastructure",
                    "tasks": [dict(t) for t in shapes],
                }
            ],
            project_id=project_id,
            milestone_id=None,
            reviewed_work_order_id=reviewed,
            reviewed_wo_title="Reviewed",
            reviewed_wo_sequence=1,
        )
        _attach_gap_tasks(
            conn,
            work_order_id=reviewed,
            project_id=project_id,
            tasks=[dict(t) for t in shapes],
            now=_NOW,
            gap_key="k",
        )
        conn.commit()
    finally:
        conn.close()

    after = measure(db)["uncheckable"]
    assert after == before, (
        f"a review run raised the uncheckable count from {before} to {after}. That count is "
        "a blocking ceiling, so a reviewer filing findings can refuse an author's push for "
        "work the author never chose to do"
    )

    # AND THE RUN ACTUALLY FILED SOMETHING, so an unmoved count is not the trivial
    # consequence of both paths having done nothing at all -- which is how this test
    # passed before while exercising neither path.
    conn = sqlite3.connect(str(db))
    try:
        filed = conn.execute(
            "SELECT COUNT(*) FROM business_tasks WHERE work_order_id = ?", (reviewed,)
        ).fetchone()[0]
        spawned = conn.execute(
            "SELECT COUNT(*) FROM business_tasks WHERE work_order_id != ?", (reviewed,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert filed > 0, "the attach path filed nothing, so an unmoved count proves nothing"
    assert spawned > 0, "the spawn path filed nothing, so only one of the two paths ran"


def test_a_spawn_whose_tasks_were_all_refused_says_so(db):
    """A tracker with no work in it must not look like a successful spawn.

    WO 175299fc, and this is production rather than test hygiene. #713 seated admission on
    the spawn path; the falsification gap builder produced tasks carrying neither a
    criterion nor a declared reason, so the criterion check refused every one and the spawned work
    order landed with ZERO tasks. It read as filed: the refusals went out on
    `unfiled_findings` while the work-order record said nothing, and the only thing that
    noticed was an integration test outside both the pre-push subset and the PR-smoke
    matrix -- seven merges later, in post-merge Full CI.

    A work order with no tasks violates the multiple-tasks rule this engine enforces
    everywhere else, so the record now carries `tasks_filed` always and
    `all_tasks_refused` when every proposed task was refused.
    """
    from core.work_orders.verify_gaps import _insert_gap_work_orders

    conn = sqlite3.connect(str(db))
    try:
        project_id = _project(conn)
        reviewed = _reviewed_wo(conn, project_id, status="closed")
        conn.commit()

        # Every task uncheckable AND undeclared -- exactly the shape the criterion check refuses.
        spawned = _insert_gap_work_orders(
            conn,
            gaps=[
                {
                    "title": "a finding whose tasks nobody can check",
                    "description": "raised by review",
                    "category": "durability",
                    "type": "cleanup",
                    "tasks": [
                        {"title": "do the thing", "description": "no criterion, no reason"},
                        {"title": "do the other thing", "description": "likewise"},
                    ],
                }
            ],
            project_id=project_id,
            milestone_id=None,
            reviewed_work_order_id=reviewed,
            reviewed_wo_title="Reviewed",
            reviewed_wo_sequence=1,
        )
        conn.commit()
    finally:
        conn.close()

    new = [r for r in spawned if r.get("work_order_id") != reviewed]
    assert new, f"nothing was spawned at all: {spawned}"
    rec = new[0]

    assert (
        rec.get("tasks_filed") == 0
    ), f"the record does not report that zero tasks were filed: {rec}"
    assert rec.get("all_tasks_refused") is True, (
        "a work order was spawned with every proposed task refused and the record does not "
        f"say so -- a tracker with no work, reading as a successful spawn: {rec}"
    )
    assert rec.get("refused_task_count") == 2, rec

    # And the refusals themselves still reach the caller, which is the other half: a
    # finding refused for lacking a criterion must be visible, not merely counted.
    assert rec.get("unfiled_findings"), f"the refusals were counted and dropped: {rec}"


def test_a_spawn_that_files_its_tasks_reports_the_count_without_the_alarm(db):
    """The marker must not fire on a healthy spawn, or it is noise that gets ignored."""
    from core.work_orders.verify_gaps import _insert_gap_work_orders

    conn = sqlite3.connect(str(db))
    try:
        project_id = _project(conn)
        reviewed = _reviewed_wo(conn, project_id, status="closed")
        conn.commit()
        spawned = _insert_gap_work_orders(
            conn,
            gaps=[
                {
                    "title": "a finding whose tasks declare their reason",
                    "description": "raised by review",
                    "category": "durability",
                    "type": "cleanup",
                    "tasks": [
                        {
                            "title": "write the adversarial test",
                            "description": "the deliverable is the test",
                            "why": (
                                "the deliverable is the test itself, so no criterion can "
                                "name it before it exists"
                            ),
                        }
                    ],
                }
            ],
            project_id=project_id,
            milestone_id=None,
            reviewed_work_order_id=reviewed,
            reviewed_wo_title="Reviewed",
            reviewed_wo_sequence=1,
        )
        conn.commit()
    finally:
        conn.close()

    rec = [r for r in spawned if r.get("work_order_id") != reviewed][0]
    assert rec.get("tasks_filed") == 1, rec
    assert (
        "all_tasks_refused" not in rec
    ), f"the alarm fired on a spawn that filed its task, so it is noise: {rec}"


def _attached_duplicates(conn, project_id):
    """Two open work orders each holding the same attached gap category."""
    ids = []
    for n in range(2):
        wo = _reviewed_wo(conn, project_id, status="in_progress")
        task_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                task_id,
                wo,
                project_id,
                f"dup {n}",
                f"[gap-attached: {wo}::shared-category]",
                "pending",
                f"2026-01-0{n + 1}T00:00:00+00:00",
                _NOW,
            ),
        )
        ids.append((task_id, wo))
    conn.commit()
    return ids


def test_a_drained_attached_task_is_traced_to_its_own_work_order(db, monkeypatch):
    """The `task.cancelled` event named the SURVIVING TASK as the work order, so a replay that
    had lost the task's skeleton rebuilt it under a task id in a work-order field.

    Drives the real drain and captures the real envelope. (A full rebuild replay of the
    drain is not covered here: that needs the projection harness, and this pins the field
    that made a replay wrong.)
    """
    import spool.writer as _writer
    from core.work_orders.verify_gaps import drain_fanned_out_categories

    emitted: list[dict] = []
    monkeypatch.setattr(_writer, "write_event", lambda env: emitted.append(env))

    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    (keep_task, keep_wo), (cancel_task, cancel_wo) = _attached_duplicates(conn, project_id)
    emitted.clear()

    result = drain_fanned_out_categories(conn, project_id, apply=True)
    conn.commit()

    assert result["attached_cancelled"] == 1
    cancelled = [e for e in emitted if e["event_type"] == "task.cancelled"]
    assert len(cancelled) == 1
    trace = cancelled[0]["trace"]
    assert trace["task_id"] == cancel_task
    assert trace["work_order_id"] == cancel_wo, "the cancelled task's OWN work order"
    assert trace["work_order_id"] != keep_task, "a task id must never sit in a work-order field"
    assert keep_wo != cancel_wo
    conn.close()


def test_the_drain_cli_reports_attached_task_duplicates_it_cancelled(
    db, tmp_path, capsys, monkeypatch
):
    """`drain-gaps --apply` that cancelled only attached duplicates said 'Nothing to drain.'"""
    import spool.writer as _writer
    from interfaces.cli.commands import work_order_query as q

    monkeypatch.setattr(_writer, "write_event", lambda env: None)
    conn = sqlite3.connect(str(db))
    project_id = _project(conn)
    _attached_duplicates(conn, project_id)
    conn.close()

    class _Paths:
        sqlite_path = db

    monkeypatch.setattr(
        "core.installed_runtime.resolve_installed_runtime_paths", lambda **_k: _Paths()
    )
    code = q._work_order_drain_gaps(
        project_id=project_id, apply=True, source_root=tmp_path, dream_studio_home=tmp_path
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "Nothing to drain" not in out
    assert "Cancelled 1 duplicate attached task(s)" in out
