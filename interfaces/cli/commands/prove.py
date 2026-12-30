"""ds prove — a runnable demonstration of the behaviors that differentiate the Dream Studio
substrate (WO-PROVE-HARNESS).

It stands up a *disposable* scratch project + authority DB, runs the demonstrations
against it, prints one PASS/FAIL line per claim with the real runtime evidence, tears the
scratch down, and exits non-zero if any claim fails — so it is usable as a CI job AND a
regression test over the substrate's actual guarantees.

HARD CONSTRAINT: it must never write to, read authority state from, or register anything in
the operator's live ``~/.dream-studio/state/studio.db``. Every demonstration runs against a
scratch home (a fresh temp dir passed as ``dream_studio_home`` to the in-process engine
calls). ``tests/integration/test_prove.py`` asserts the live authority DB is byte-for-byte unchanged across a run.

The claims:
  1. a defect cannot close while its symptom reproduces  (originating-symptom close gate)
  2. graders are blind to the claimed task list (anti-self-certification prompt asymmetry)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import tempfile
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
_NOW = "2026-01-01T00:00:00.000000Z"  # pre-change-impact-cutover so close is not gated on it


def register(subcommands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Attach the ``prove`` subparser."""
    p = subcommands.add_parser(
        "prove",
        help="Demonstrate the substrate guarantees against a scratch project",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable JSON result, not the transcript",
    )
    p.add_argument("--keep", action="store_true", help="Keep the scratch dir (debugging)")


def dispatch(
    args: argparse.Namespace,
    *,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    return prove_main(as_json=getattr(args, "json", False), keep=getattr(args, "keep", False))


# ── scratch harness ───────────────────────────────────────────────────────────────


class _Scratch:
    """A disposable project + authority DB. Never the operator's live state."""

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="ds-prove-"))
        self.home = self.root / "home"
        # The hook resolves its DB from Path.home()/.dream-studio/state; the engine calls
        # resolve it from dream_studio_home/state. ds_home is the shared parent of state/.
        self.ds_home = self.home / ".dream-studio"
        state = self.ds_home / "state"
        state.mkdir(parents=True, exist_ok=True)
        self.db = state / "studio.db"
        self.project_dir = self.root / "project"
        (self.project_dir / "src").mkdir(parents=True, exist_ok=True)
        self.project_id = str(uuid.uuid4())
        self.milestone_id = str(uuid.uuid4())

        from core.config.sqlite_bootstrap import bootstrap_database

        bootstrap_database(self.db)
        self._seed()

    def _seed(self) -> None:
        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute(
                # event-backed-write: this row lives in a DISPOSABLE scratch authority that `prove` creates and tears down, so it is never rebuilt and nothing needs to replay it -- the run sets DREAM_STUDIO_HOME and DREAM_STUDIO_DB_PATH at a temp dir for the whole process. Emitting canonical events here would write to the OPERATOR's live spool, which is the defect WO 8bd297f1 fixed (4194 connections, measured).
                "INSERT INTO business_projects"
                " (project_id, name, description, status, project_path, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (self.project_id, "prove-scratch", "", "active", str(self.project_dir), _NOW, _NOW),
            )
            conn.execute(
                # event-backed-write: this row lives in a DISPOSABLE scratch authority that `prove` creates and tears down, so it is never rebuilt and nothing needs to replay it -- the run sets DREAM_STUDIO_HOME and DREAM_STUDIO_DB_PATH at a temp dir for the whole process. Emitting canonical events here would write to the OPERATOR's live spool, which is the defect WO 8bd297f1 fixed (4194 connections, measured).
                "INSERT INTO business_milestones"
                " (milestone_id, project_id, title, status, order_index, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (self.milestone_id, self.project_id, "M1", "active", 1, _NOW, _NOW),
            )
            conn.commit()
        finally:
            conn.close()

    def add_work_order(
        self, *, status: str, wo_type: str = "cleanup", title: str = "Scratch WO"
    ) -> str:
        wo_id = str(uuid.uuid4())
        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute(
                # event-backed-write: this row lives in a DISPOSABLE scratch authority that `prove` creates and tears down, so it is never rebuilt and nothing needs to replay it -- the run sets DREAM_STUDIO_HOME and DREAM_STUDIO_DB_PATH at a temp dir for the whole process. Emitting canonical events here would write to the OPERATOR's live spool, which is the defect WO 8bd297f1 fixed (4194 connections, measured).
                "INSERT INTO business_work_orders"
                " (work_order_id, project_id, milestone_id, title, description,"
                "  work_order_type, status, sequence_order, created_at, updated_at, last_updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    wo_id,
                    self.project_id,
                    self.milestone_id,
                    title,
                    "desc",
                    wo_type,
                    status,
                    1,
                    _NOW,
                    _NOW,
                    _NOW,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return wo_id

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


# ── Claim 1 — a defect cannot close while its symptom reproduces ─────────────────────


def _claim_defect_symptom_gate(s: _Scratch) -> tuple[bool, str]:
    """Register a defect WO whose originating_symptom SQL still reproduces, show close BLOCKED,
    then satisfy the symptom and show the SAME close succeeding — both halves, so the gate is
    proven discriminating rather than simply broken. Runs the real close_work_order path."""
    from core.work_orders.close import close_work_order
    from core.work_orders.run_identity import launched_run

    sentinel = str(uuid.uuid4())
    # Symptom: the defect is "fixed" only when a row with this sentinel exists.
    symptom = (
        "SQL-CHECK: SELECT COUNT(*) FROM business_projects WHERE description = '%s'" % sentinel
    )
    # PUSHED, NOT in_progress. Close now accepts only pushed or ci_issues -- the phase the
    # work is actually in when it reaches this gate -- and refuses everything else before
    # any other gate runs, --force included. Seeding in_progress here made every close in
    # this claim phase-refused before originating_symptom was ever consulted: "BLOCKED"
    # was true for the wrong reason, and the second close, meant to demonstrate the gate
    # LIFTING, failed exactly the same way the first one did (main red, 2026-09-23).
    wo_id = s.add_work_order(status="pushed", title="Defect: symptom must not reproduce")

    conn = sqlite3.connect(str(s.db))
    try:
        # One task, marked complete; a passing executable AC so only the symptom can block.
        task_id = str(uuid.uuid4())
        conn.execute(
            # event-backed-write: this row lives in a DISPOSABLE scratch authority that `prove` creates and tears down, so it is never rebuilt and nothing needs to replay it -- the run sets DREAM_STUDIO_HOME and DREAM_STUDIO_DB_PATH at a temp dir for the whole process. Emitting canonical events here would write to the OPERATOR's live spool, which is the defect WO 8bd297f1 fixed (4194 connections, measured).
            "INSERT INTO business_tasks"
            " (task_id, work_order_id, project_id, title, description, acceptance_criteria,"
            "  status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                wo_id,
                s.project_id,
                "Fix it",
                "do it",
                "SQL-CHECK: SELECT COUNT(*) FROM business_projects",
                "complete",
                _NOW,
                _NOW,
            ),
        )
        conn.execute(
            "UPDATE business_work_orders SET originating_symptom = ? WHERE work_order_id = ?",
            (symptom, wo_id),
        )
        # Tests are run by a different agent than the one that wrote the work, and the close
        # compares them, so the scenario says who did the work: one run completed the task, and the
        # closes below are made by a separate launched verifier.
        conn.execute(
            # event-backed-write: scratch authority, see above -- the author stamp the close reads, planted where the projection would land it.
            "INSERT INTO business_canonical_events"
            " (event_id, event_type, event_timestamp, trace, payload, work_order_id, task_id)"
            " VALUES (?, 'task.completed', ?, ?, '{}', ?, ?)",
            (str(uuid.uuid4()), _NOW, json.dumps({"author_run": "r-prove-author"}), wo_id, task_id),
        )
        conn.commit()
    finally:
        conn.close()

    # A fast stub grader so any independent_review gate resolves without a vendor CLI.
    stub = s.root / "grader_stub.py"
    stub.write_text(
        "import sys, json\nsys.stdin.read()\n"
        'print(json.dumps({"completion_score":1.0,"correctness_score":1.0,'
        '"quality_score":1.0,"passed":True,"summary":"stub","gaps":[]}))\n',
        encoding="utf-8",
    )
    prior_stub = os.environ.get("DS_GRADER_STUB")
    os.environ["DS_GRADER_STUB"] = str(stub)
    try:
        with launched_run("r-prove-verifier"):
            blocked = close_work_order(
                work_order_id=wo_id, source_root=REPO_ROOT, dream_studio_home=s.ds_home
            )
        blocked_ok = (not blocked.get("ok")) and any(
            "originating_symptom" in str(f) for f in blocked.get("failures", [])
        )

        # Satisfy the symptom: insert the sentinel row the SQL-CHECK looks for.
        conn = sqlite3.connect(str(s.db))
        try:
            conn.execute(
                # event-backed-write: this row lives in a DISPOSABLE scratch authority that `prove` creates and tears down, so it is never rebuilt and nothing needs to replay it -- the run sets DREAM_STUDIO_HOME and DREAM_STUDIO_DB_PATH at a temp dir for the whole process. Emitting canonical events here would write to the OPERATOR's live spool, which is the defect WO 8bd297f1 fixed (4194 connections, measured).
                "INSERT INTO business_projects"
                " (project_id, name, description, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?)",
                (str(uuid.uuid4()), "sentinel", sentinel, "archived", _NOW, _NOW),
            )
            conn.commit()
        finally:
            conn.close()

        with launched_run("r-prove-verifier"):
            reclosed = close_work_order(
                work_order_id=wo_id, source_root=REPO_ROOT, dream_studio_home=s.ds_home
            )
        reopen_ok = bool(reclosed.get("ok"))
    finally:
        if prior_stub is None:
            os.environ.pop("DS_GRADER_STUB", None)
        else:
            os.environ["DS_GRADER_STUB"] = prior_stub

    passed = blocked_ok and reopen_ok
    evidence = (
        "with symptom reproducing → close BLOCKED: "
        + "; ".join(str(f) for f in blocked.get("failures", []))[:300]
        + f"\n  after satisfying the symptom → close ok={reclosed.get('ok')}"
    )
    return passed, evidence


# ── Claim 2 — graders are blind to the claimed task list ─────────────────────────────


def _claim_graders_blind_to_tasks(_s: _Scratch) -> tuple[bool, str]:
    """Construct the three grader prompts exactly as verify does and assert the asymmetry on
    the constructed prompts (not on prose): the completion grader receives the task list AND
    the diff, but the correctness and quality graders receive ONLY the diff. This is the
    anti-self-certification property — a grader that cannot see the claimed task list cannot
    be steered by it."""
    from core.work_orders.verify_prompts import (
        _COMPLETION_PROMPT_TEMPLATE,
        _CORRECTNESS_PROMPT_TEMPLATE,
        _QUALITY_PROMPT_TEMPLATE,
    )

    task_marker = "TASKLIST-SENTINEL-9f3a: implement the widget"
    diff_marker = "DIFF-SENTINEL-2b1c +def widget(): ..."

    completion = _COMPLETION_PROMPT_TEMPLATE.format(
        title="Scratch WO",
        work_order_id="00000000",
        work_order_type="cleanup",
        task_list=task_marker,
        git_diff=diff_marker,
        # WO-MULTIROOT-REVIEW task 9 added this placeholder. Updating prove in the SAME
        # commit is the lesson from #684: the correctness template gained three
        # placeholders, prove still formatted it with git_diff alone, and main went red
        # with KeyError: 'rules_provenance' -- past a unit sweep that never reached
        # tests/integration.
        direction_context="  (prove harness: no surrounding work orders)",
        # WO-DETERMINISTIC-FIRST added {computed_facts}. Supplied HERE, in the same
        # change, for exactly the reason the comment above records: the rebase that
        # brought that placeholder onto main left this call formatting the template
        # without it, which is KeyError: 'computed_facts' -- the #684 failure again,
        # in the same file, from the same cause.
        computed_facts="  (prove harness: no computed facts)",
    )
    # WO-MULTIROOT-REVIEW made the correctness rules RESOLVED rather than hardcoded, so
    # the template gained rules_block / rules_provenance / rule_count. Formatting it with
    # git_diff alone now raises KeyError: 'rules_provenance', which is what turned this
    # claim red on main.
    #
    # The claim under test is that the correctness grader never sees the task list, so the
    # rules content is irrelevant here -- but it must be SOMETHING, and it must be
    # something that could not be mistaken for a task list.
    correctness = _CORRECTNESS_PROMPT_TEMPLATE.format(
        git_diff=diff_marker,
        rules_block="(1) a placeholder rule for this demonstration",
        rules_provenance="prove harness: rules not resolved from a project",
        rule_count=1.0,
    )
    quality = _QUALITY_PROMPT_TEMPLATE.format(git_diff=diff_marker)

    task_asymmetry = (
        task_marker in completion and task_marker not in correctness and task_marker not in quality
    )
    diff_everywhere = all(diff_marker in p for p in (completion, correctness, quality))
    passed = task_asymmetry and diff_everywhere
    evidence = (
        f"task list in completion prompt: {task_marker in completion}; "
        f"in correctness: {task_marker in correctness}; in quality: {task_marker in quality}\n"
        f"  diff present in all three: {diff_everywhere}"
    )
    return passed, evidence


# ── orchestration ───────────────────────────────────────────────────────────────────

_CLAIMS = [
    ("a defect cannot close while its symptom reproduces", _claim_defect_symptom_gate),
    ("graders are blind to the claimed task list", _claim_graders_blind_to_tasks),
]


def prove_main(*, as_json: bool = False, keep: bool = False) -> int:
    scratch = _Scratch()
    results: list[dict] = []

    # POINT THE WHOLE PROCESS AT THE SCRATCH HOME, not just the calls that take an argument.
    #
    # Measured: a full run grew the operator's live studio.db by ~692KB, and tracing
    # sqlite3.connect during claim 2 recorded 189 connections to the live file from
    # spool/ingestor.py. The claim passes `dream_studio_home=` to close_work_order, which
    # covers the authority work that function does itself -- but closing a work order EMITS
    # EVENTS, and the spool ingestor resolves its own database through core/config/paths.py,
    # which reads DREAM_STUDIO_HOME and otherwise falls back to the real home. An argument
    # cannot reach a component that never receives it.
    #
    # Set for the RUN rather than for the one claim that was caught: claims 1, 3 and 4
    # measured clean, but by what they happen to exercise, not by construction. The next
    # claim that emits an event would be a fresh instance of the same bug.
    # TWO VARIABLES, because two resolvers answer "where is the authority" and they read
    # different ones. core/config/paths.py::user_data_dir honours DREAM_STUDIO_HOME;
    # core/config/database.py::_default_db_path honours DREAM_STUDIO_DB_PATH and otherwise
    # goes straight to Path.home(). Setting only the first left 4194 live connections in a
    # traced run -- the spool ingestor asks the second resolver.
    _overrides = {
        "DREAM_STUDIO_HOME": str(scratch.ds_home),
        "DREAM_STUDIO_DB_PATH": str(scratch.db),
    }
    _prior = {name: os.environ.get(name) for name in _overrides}
    os.environ.update(_overrides)
    try:
        for idx, (title, fn) in enumerate(_CLAIMS, start=1):
            try:
                passed, evidence = fn(scratch)
            except Exception as exc:  # a claim that errors is a FAIL, never a silent pass
                passed, evidence = False, f"(claim raised: {type(exc).__name__}: {exc})"
            results.append({"claim": idx, "title": title, "passed": passed, "evidence": evidence})
    finally:
        # Restore, including the unset case: prove runs inside test sessions that set this
        # themselves, and leaking a temp path into them would break their isolation instead.
        for name, value in _prior.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        if not keep:
            scratch.cleanup()

    all_passed = all(r["passed"] for r in results)
    if as_json:
        print(json.dumps({"ok": all_passed, "scratch_isolated": True, "claims": results}, indent=2))
        return 0 if all_passed else 1

    lines = [
        "ds prove — Dream Studio substrate enforcement demonstration",
        f"Scratch project + authority DB: {scratch.root}" + ("" if keep else " (torn down)"),
        "The operator's live ~/.dream-studio/state/studio.db is never touched.",
        "",
    ]
    for r in results:
        lines.append(f"CLAIM {r['claim']} — {r['title']}")
        for ln in str(r["evidence"]).splitlines():
            lines.append(f"  {ln}")
        lines.append(f"  → {'PASS' if r['passed'] else 'FAIL'}")
        lines.append("")
    passed_n = sum(1 for r in results if r["passed"])
    lines.append(f"RESULT: {passed_n}/{len(results)} claims passed")
    print("\n".join(lines))
    return 0 if all_passed else 1
