"""Gate-check predicates for work-order close.

WO-GF-WO-LIFECYCLE: split from ``core/work_orders/close.py``. Holds the
per-gate predicate (``run_gate_check``), the always-on executable-AC gate
(``_run_ac_gate``), the originating-symptom regression check, the task-read
helper, the pre/post gate evaluator, and the tasks-done completeness gate
(``_check_tasks_done`` — a NEW function whose body is extracted verbatim from
``close_work_order``'s former inline block). No logic changes otherwise —
extracted verbatim from the original module.
"""

from __future__ import annotations

import re as _re

import sqlite3
from pathlib import Path
from typing import Any

from .close_shared import _artifact_text, _artifact_with_envelope

# WO-VERDICT-PARTIAL-WRITE task 2. Provenance envelopes were introduced by
# WO-VERIFY-PROVENANCE on 2026-08-19; artifacts stored before that date have no
# envelope through no fault of their own, and the gates accept them so historical
# WOs stay closeable. That exception was written as "any artifact lacking an
# envelope", which is broader than the fact it was meant to accommodate — and it
# is what let a partial write made TODAY through, where it was read as a failed
# review and blocked a close on work that had passed.
#
# A work order created after the cutover has no legacy claim: its artifacts were
# always going to be enveloped, so an envelope-less one is either hand-written or
# half-written, and both should be rejected rather than believed.
_PROVENANCE_CUTOVER = "2026-08-19"


#: EVERY GATE NAME ``run_gate_check`` CAN ACTUALLY RUN. Gate names arrive as data --
#: ``business_work_order_types.pre_build_gate`` and ``post_build_gate``, split on ``|`` --
#: so a name is whatever a row says it is. The dispatch below was an if-chain ending in an
#: unconditional ``return True, ""``, which meant A GATE NOBODY IMPLEMENTED WAS
#: INDISTINGUISHABLE FROM A GATE THAT PASSED: a typo in a seed row, a gate renamed on one
#: side only, or an external project's own type row naming something aspirational all
#: closed the work order clean and said nothing.
#:
#: That is the opposite of what this module already decided one screen down, where
#: ``_symptom_check_failure`` records that AN UNRECOGNISED CHECK KIND FAILS CLOSED,
#: "matching ``run_executable_checks``, which already refuses an unknown ``*-CHECK:``
#: token". Two unrecognised-token paths in one file disagreed about which way to fail.
#:
#: Nothing was being skipped when this was written -- all ten gate names seeded by
#: migration 142 are handled. That is the point: the hole was reachable only by a future
#: edit, which is exactly the kind this repo keeps finding after the fact.
KNOWN_GATES = frozenset(
    {
        "all_tests_pass",
        "anti_slop_passed",
        "api_contract_and_security_review",
        "api_contract_exists",
        "design_brief_locked",
        "design_critique",
        "game_validate",
        "independent_review",
        "independent_review_passed",
        "security_scan",
        "spec_approved",
    }
)


#: The three states a previewed gate can be in. NOT_RUN is its own state, never PASS and never
#: FAIL: a gate whose evidence could not be gathered without executing something says so, and
#: a caller that wants a yes/no cannot get one out of it by accident.
GATE_PASS = "pass"
GATE_FAIL = "fail"
GATE_NOT_RUN = "not_run"


def _require_not_run_sink(
    run_checks: bool, not_run: list[str] | None, read_planning_dir: bool = True
) -> None:
    """A non-executing evaluation needs somewhere to say what it did not do.

    ``run_gate_check`` and ``_run_ac_gate`` return a bare pass/fail. Without a sink, a gate
    that skipped its execution would return the same ``(True, "")`` as one that ran and
    passed -- the exact collapse this mode exists to prevent -- so the combination is
    refused rather than defaulted. The same holds for ``read_planning_dir=False``.
    """
    if not (run_checks and read_planning_dir) and not_run is None:
        raise ValueError(
            "run_checks=False or read_planning_dir=False needs a not_run list: a gate that was"
            " not evaluated must be able to report that, or it reads as a pass"
        )


def _disk_not_run(not_run: list[str] | None, gate: str, what: str) -> tuple[bool, str]:
    """A gate that reads ``what`` from ``.planning`` on disk, called by a process that has no
    project directory to read it from. ``(True, "")`` with a note, which the caller turns into
    ``not_run``; it is never "not found", because the file was never looked for."""
    assert not_run is not None
    not_run.append(
        f"{gate}: not evaluated -- it reads {what} from the project's .planning directory,"
        " and this process has no project directory to read it from"
    )
    return True, ""


def _absent_and_unreadable(
    work_order_id: str,
    kind: str,
    db_path: Path | None,
    read_planning_dir: bool,
    not_run: list[str] | None,
    gate: str,
) -> bool:
    """True, with a note, when an artifact gate has nothing to judge and no way to look further.

    These gates read the authority first and ``.planning`` on disk as a fallback. With a
    readable directory nothing changes. Without one, an artifact the authority holds is judged
    as usual (the disk is never reached), and one it does not hold is NOT reported as missing:
    it may exist on disk where this process cannot look.
    """
    if read_planning_dir:
        return False
    from core.work_orders.artifacts import get_wo_artifact_envelope

    content, _ = get_wo_artifact_envelope(work_order_id, kind, db_path=db_path)
    if content is not None:
        return False
    assert not_run is not None
    not_run.append(
        f"{gate}: not evaluated -- no {kind} artifact in the authority, and its on-disk copy"
        " under .planning cannot be located: this process has no project directory to read it"
        " from"
    )
    return True


def _envelope_absence_is_legacy(conn: Any, work_order_id: str) -> bool:
    """True when this WO predates provenance envelopes, so a missing one is expected.

    Fails OPEN (returns True) when the WO's creation date cannot be read: refusing
    to close a work order because its own timestamp is unreadable would be a worse
    failure than accepting one envelope-less artifact, and the staleness check still
    applies to everything that does carry an envelope.
    """
    created = _wo_created_at(conn, work_order_id)
    if not isinstance(created, str) or not created:
        return True
    return created[:10] < _PROVENANCE_CUTOVER


def _envelope_required(
    conn: Any, work_order_id: str, envelope: dict[str, Any] | None, artifact: str, remedy: str
) -> str | None:
    """Reject an envelope-less artifact unless this WO predates provenance.

    WO-VERDICT-PARTIAL-WRITE task 2, widened after its own verify found the fix had
    been applied to ONE of the three envelope-aware gates while the comment claimed
    all of them. A comment describing a broader fix than the code performs is worse
    than no comment: it makes the remaining hole look closed. One helper, three call
    sites, so the rule cannot drift apart again.
    """
    if envelope:
        return None
    if _envelope_absence_is_legacy(conn, work_order_id):
        return None
    return (
        f"{artifact} lacks a provenance envelope. This work order postdates the"
        f" provenance cutover ({_PROVENANCE_CUTOVER}), so its artifact should carry"
        f" one — an envelope-less artifact is hand-written or half-written. {remedy}"
    )


def _provenance_staleness(
    envelope: dict[str, Any] | None,
    *,
    work_order_id: str,
    conn: Any,
    db_path: Path | None,
    run_checks: bool = True,
    not_run: list[str] | None = None,
) -> str | None:
    """WO-scoped staleness: WO-attributed commits landed after the artifact's sha.

    Returns a human-readable staleness description, or None when the artifact is
    fresh or staleness cannot be determined (no envelope/sha, no git, unknown sha
    — envelope *presence* is enforced separately by gates that require it).

    ``run_checks=False`` is the non-executing preview: the comparison needs ``git log`` in
    the project's repository, which is a subprocess, so it is not made. Where the executing
    path WOULD have run git, this appends to ``not_run`` and returns None; where it would
    have returned None without git (no envelope, no recorded sha), it does the same.
    """
    _require_not_run_sink(run_checks, not_run)
    if not envelope:
        return None
    sha = envelope.get("head_commit_sha")
    if not sha or db_path is None:
        return None
    if not run_checks:
        assert not_run is not None
        not_run.append(
            f"provenance staleness not checked: comparing the artifact's recorded commit"
            f" ({sha[:12]}) with the repository needs `git log`, which a non-executing"
            " preview does not start"
        )
        return None
    from core.work_orders.artifact_envelope import wo_commits_after
    from core.work_orders.verify import resolve_project_root

    title: str | None = None
    try:
        row = conn.execute(
            "SELECT title FROM business_work_orders WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
        title = row[0] if row else None
    except Exception:
        pass
    newer = wo_commits_after(
        sha, resolve_project_root(work_order_id, db_path), work_order_id, title=title
    )
    if newer:
        return (
            f"{len(newer)} work-order commit(s) landed after it was produced "
            f"(at {sha[:12]}; newest {newer[0][:12]})"
        )
    return None


def run_gate_check(
    gate_name: str | None,
    *,
    planning_root: Path,
    work_order_id: str,
    project_id: str,
    conn: Any,
    db_path: Path | None = None,
    run_checks: bool = True,
    not_run: list[str] | None = None,
    read_planning_dir: bool = True,
) -> tuple[bool, str]:
    """Return (passed, failure_reason). failure_reason is empty string when passed=True.

    ``read_planning_dir=False`` says this process has no project directory: a gate that reads
    ``.planning`` on disk is reported in ``not_run`` instead of failing as "not found". Like
    ``run_checks=False`` it needs ``not_run``; the default reads the disk as it always has.

    ``run_checks=False`` evaluates only what can be read: it starts no subprocess, sends no
    request and writes no event. Whatever the gate would have had to execute to decide is
    appended to ``not_run`` instead, so ``(True, "")`` with a non-empty ``not_run`` means
    "nothing read so far objects, and these parts were NOT evaluated" -- never "passed".
    ``not_run`` is required in that mode (see ``_require_not_run_sink``). A definite failure
    that needs no execution is still returned as a failure, ahead of anything not run.

    The optional ``db_path`` argument is used by the ``all_tests_pass`` gate to
    execute TEST-CHECKs from the WO's task acceptance criteria. Without a db_path
    (or with no TEST-CHECK registered) that gate fails as UNVERIFIED — the legacy
    ``test-results.md`` file-presence fallback was retired by WO-CI-COMPLETENESS,
    since a hand-writable file containing "PASSED" is not evidence.
    """
    _require_not_run_sink(run_checks, not_run, read_planning_dir)
    if not gate_name:
        return True, ""

    wo_dir = planning_root / "work-orders" / work_order_id

    if gate_name == "design_brief_locked":
        try:
            # The newest brief is the one that counts (as in `ds design-brief show`): an
            # older locked brief behind a newer draft does not satisfy the gate.
            row = conn.execute(
                "SELECT 1 FROM business_design_briefs WHERE project_id = ?"
                " AND brief_id = (SELECT brief_id FROM business_design_briefs"
                "   WHERE project_id = ? ORDER BY created_at DESC LIMIT 1)"
                " AND status = 'locked'",
                (project_id, project_id),
            ).fetchone()
        except sqlite3.OperationalError:
            try:
                row = conn.execute(
                    "SELECT 1 FROM ds_documents"
                    " WHERE doc_type = 'design_brief' AND project_id = ? LIMIT 1",
                    (project_id,),
                ).fetchone()
            except sqlite3.OperationalError:
                row = None
        if row is None:
            return False, "design_brief_locked: no locked design brief found for this project"
        # WO-BRIEF-CURRENCY: existence is not currency. A brief locked in May
        # satisfied this gate in August, after months of UI work had moved the
        # surfaces it describes — so a UI work order could close against a brief
        # that no longer described the design. Currency is derived from authority
        # state (UI-class work orders closing after the lock), which needs no repo
        # introspection and so works for an external project too.
        from core.gates.brief_currency import currency_failure

        _stale_brief = currency_failure(project_id, conn=conn, db_path=db_path)
        if _stale_brief:
            return False, f"design_brief_locked: {_stale_brief}"
        return True, ""

    if gate_name == "api_contract_exists":
        from core.gates.spec_ratification import evaluate_api_contract

        if _absent_and_unreadable(
            work_order_id, "api_contract", db_path, read_planning_dir, not_run, gate_name
        ):
            return True, ""
        contract, _contract_env = _artifact_with_envelope(
            work_order_id, wo_dir, "api_contract", db_path
        )
        _missing_env = _envelope_required(
            conn,
            work_order_id,
            _contract_env,
            "api-contract.md",
            "Regenerate the contract and store it via set_wo_artifact.",
        )
        if _missing_env and contract is not None:
            return False, f"api_contract_exists: {_missing_env}"
        _stale = _provenance_staleness(
            _contract_env,
            work_order_id=work_order_id,
            conn=conn,
            db_path=db_path,
            run_checks=run_checks,
            not_run=not_run,
        )
        if _stale:
            return False, (
                f"api_contract_exists: api-contract.md is stale — {_stale}. "
                "Regenerate the contract and re-store the artifact."
            )
        ok, reason = evaluate_api_contract(contract, _wo_created_at(conn, work_order_id))
        return (True, "") if ok else (False, f"api_contract_exists: {reason}")

    if gate_name == "api_contract_and_security_review":
        from core.gates.spec_ratification import evaluate_api_contract

        if _absent_and_unreadable(
            work_order_id, "api_contract", db_path, read_planning_dir, not_run, gate_name
        ):
            return True, ""
        contract = _artifact_text(work_order_id, wo_dir, "api_contract", db_path)
        ok, reason = evaluate_api_contract(contract, _wo_created_at(conn, work_order_id))
        if not ok:
            return False, f"api_contract_and_security_review: {reason}"
        if _absent_and_unreadable(
            work_order_id, "security_scan", db_path, read_planning_dir, not_run, gate_name
        ):
            return True, ""
        if _artifact_text(work_order_id, wo_dir, "security_scan", db_path) is None:
            return False, "api_contract_and_security_review: security-scan.md not found"
        return True, ""

    if gate_name == "spec_approved":
        if not read_planning_dir:
            return _disk_not_run(not_run, gate_name, "spec.md")
        if not (wo_dir / "spec.md").is_file():
            return False, "spec_approved: spec.md not found"
        return True, ""

    if gate_name == "all_tests_pass":
        # Real execution: run TEST-CHECKs from the WO's task ACs (via run_executable_checks).
        # No db_path, or no TEST-CHECK registered across the WO's tasks, means the gate
        # has nothing to execute — it fails as UNVERIFIED below. There is no
        # file-presence fallback (WO-CI-COMPLETENESS retired it).
        if db_path is not None:
            _tasks = _read_wo_tasks(conn, work_order_id)
            if run_checks:
                from core.work_orders.verify import resolve_project_root, run_executable_checks

                _proot = resolve_project_root(work_order_id, db_path)
                _ac_results = run_executable_checks(_tasks, db_path, project_root=_proot)
            else:
                # Parse only: which TEST-CHECKs are registered is readable without running
                # them, and so is the absence of any (that is the UNVERIFIED failure below).
                from core.work_orders.verify_executor import preview_executable_checks

                _proot = None
                _ac_results = preview_executable_checks(_tasks, db_path)
            _test_checks: list[dict[str, Any]] = []
            for _task_checks in _ac_results.values():
                _test_checks.extend(c for c in _task_checks if c.get("kind") == "TEST-CHECK")
            if _test_checks and not run_checks:
                assert not_run is not None
                not_run.append(
                    f"all_tests_pass: {len(_test_checks)} TEST-CHECK(s) registered and not run"
                    " -- running them starts a subprocess, which a non-executing preview does"
                    " not do, so this gate has no verdict"
                )
                return True, ""
            if _test_checks:
                _failed = [c for c in _test_checks if not c.get("passed")]
                # MISADDRESSED IS NOT FAILED (WO-VERIFY-GRADES-DELIVERY). A check that
                # could not FIND its target (pytest exit 4/5) says nothing about the
                # work: on 2026-08-19 three TEST-CHECKs reported FAILED for work that
                # was merged and green on three platforms, purely because the working
                # tree was on another branch. Reported as its own state so the
                # operator is told to fix the ADDRESS, not the code — and so this
                # never reads as a false verdict about the work either way.
                _unaddressed = [c for c in _failed if c.get("unaddressed")]
                if _unaddressed and len(_unaddressed) == len(_failed):
                    _detail = "; ".join(
                        f"{c['expr']!r}: {c.get('error') or 'target not found'}"
                        for c in _unaddressed[:3]
                    )
                    return False, (
                        f"all_tests_pass: UNVERIFIED — {len(_unaddressed)} TEST-CHECK(s)"
                        f" could not be RUN (target not found), none actually failed."
                        f" This is not a verdict about the work: verify from the"
                        f" branch/commit where it landed, or repoint the criterion —"
                        f" {_detail}{_delivered_state_hint(work_order_id, _proot, db_path)}"
                    )
                if _failed:
                    _detail = "; ".join(
                        c.get("error") or f"TEST-CHECK {c['expr']!r} failed" for c in _failed[:3]
                    )
                    _note = (
                        f" ({len(_unaddressed)} of these could not be run at all —"
                        " misaddressed rather than failing)"
                        if _unaddressed
                        else ""
                    )
                    return False, (
                        f"all_tests_pass: {len(_failed)} TEST-CHECK(s) failed{_note} — {_detail}"
                    )
                return True, ""
        # WO-CI-COMPLETENESS: the legacy Path B fallback (test-results.md containing
        # the string "PASSED" — a hand-writable, never-freshness-checked file) is
        # RETIRED. With no executable TEST-CHECKs and no db context this gate is
        # UNVERIFIED and says so explicitly, naming the remediation.
        return False, (
            "all_tests_pass: UNVERIFIED — no TEST-CHECK acceptance criteria are"
            " registered across this WO's tasks (or no db context to execute them)."
            " Register a TEST-CHECK AC (bare pytest node-id or 'cmd: ...') on a task,"
            " or attest a design-only WO via: ds work-order attest."
            " The test-results.md string fallback is retired."
        )

    if gate_name == "design_critique":
        import re as _re

        if not read_planning_dir:
            return _disk_not_run(not_run, gate_name, "design-critique.md")
        critique_path = wo_dir / "design-critique.md"
        if not critique_path.is_file():
            return False, "design_critique: design-critique.md not found"
        from core.work_orders.artifact_envelope import unwrap as _unwrap

        content, _critique_env = _unwrap(critique_path.read_text(encoding="utf-8"))
        _missing_env = _envelope_required(
            conn,
            work_order_id,
            _critique_env,
            "design-critique.md",
            "Re-run website:critique and store the result via set_wo_artifact.",
        )
        if _missing_env:
            return False, f"design_critique: {_missing_env}"
        _stale = _provenance_staleness(
            _critique_env,
            work_order_id=work_order_id,
            conn=conn,
            db_path=db_path,
            run_checks=run_checks,
            not_run=not_run,
        )
        if _stale:
            return False, (
                f"design_critique: design-critique.md is stale — {_stale}. "
                "Re-run website:critique and re-store the artifact."
            )
        if content is None:
            return False, "design_critique: design-critique.md is empty"
        match = _re.search(r"Score:\s*(\d+)/(\d+)", content)
        if not match:
            return False, "design_critique: no 'Score: N/M' found in design-critique.md"
        score = int(match.group(1))
        if score < 3:
            return False, f"design_critique: score {score} is below minimum 3"
        return True, ""

    if gate_name == "security_scan":
        if _absent_and_unreadable(
            work_order_id, "security_scan", db_path, read_planning_dir, not_run, gate_name
        ):
            return True, ""
        content, _scan_env = _artifact_with_envelope(
            work_order_id, wo_dir, "security_scan", db_path
        )
        if content is None:
            return False, "security_scan: security-scan.md not found"
        # WO-VERDICT-PARTIAL-WRITE task 2: the envelope-less exception is scoped to
        # ACTUAL legacy artifacts. independent_review already rejects an
        # envelope-less verdict outright (measured, not assumed), but this gate and
        # the other artifact gates accept one — which means a hand-written or
        # half-written security scan passes today. A WO created after the provenance
        # cutover has no legacy claim: its scan was always going to be enveloped, so
        # an envelope-less one is either hand-authored or interrupted, and both
        # should be rejected rather than believed.
        _missing_env = _envelope_required(
            conn,
            work_order_id,
            _scan_env,
            "security-scan.md",
            "Re-run the security audit and store the result via set_wo_artifact.",
        )
        if _missing_env:
            return False, f"security_scan: {_missing_env}"
        # WO-VERIFY-PROVENANCE: enveloped scans must not predate newer WO commits.
        _stale = _provenance_staleness(
            _scan_env,
            work_order_id=work_order_id,
            conn=conn,
            db_path=db_path,
            run_checks=run_checks,
            not_run=not_run,
        )
        if _stale:
            return False, (
                f"security_scan: security-scan.md is stale — {_stale}. "
                "Re-run the security audit and re-store the artifact."
            )
        from core.gates.security_verdict import is_security_blocked

        if is_security_blocked(content):
            return False, "security_scan: security-scan.md reports a BLOCKED finding"
        return True, ""

    if gate_name == "game_validate":
        if not read_planning_dir:
            return _disk_not_run(not_run, gate_name, "game-validate.md")
        if not (wo_dir / "game-validate.md").is_file():
            return False, "game_validate: game-validate.md not found"
        return True, ""

    if gate_name == "anti_slop_passed":
        if not read_planning_dir:
            return _disk_not_run(not_run, gate_name, "lint-results.md")
        lint_path = wo_dir / "lint-results.md"
        if not lint_path.is_file():
            return False, (
                "anti_slop_passed: lint-results.md not found. Run a design lint check "
                "and record its PASSED or BLOCKED result for this work order; the optional "
                "catalog provides the ds-website lint-artifact.py helper."
            )
        _lint_content = lint_path.read_text(encoding="utf-8")
        if "BLOCKED" in _lint_content.upper():
            return False, "anti_slop_passed: lint-results.md contains BLOCKED"
        if "PASSED" not in _lint_content.upper():
            return False, "anti_slop_passed: lint-results.md does not contain PASSED"
        return True, ""

    if gate_name == "independent_review_passed":
        if not read_planning_dir:
            return _disk_not_run(not_run, gate_name, "independent-review.md")
        review_path = wo_dir / "independent-review.md"
        if not review_path.is_file():
            return False, (
                "independent_review_passed: independent-review.md not found. "
                "The execute-work-orders workflow writes this via the independent-review node."
            )
        content = review_path.read_text(encoding="utf-8")
        if "VERDICT: PASS" not in content.upper().replace(" ", "").replace("\n", ""):
            # Accept both "VERDICT: PASS" and "VERDICT:PASS"
            import re as _re

            if not _re.search(r"VERDICT\s*:\s*PASS", content, _re.IGNORECASE):
                return (
                    False,
                    "independent_review_passed: independent-review.md does not contain 'VERDICT: PASS'",
                )
        return True, ""

    if gate_name == "independent_review":
        import json as _json

        if _absent_and_unreadable(
            work_order_id, "review_verdict", db_path, read_planning_dir, not_run, gate_name
        ):
            return True, ""
        verdict_raw, verdict_envelope = _artifact_with_envelope(
            work_order_id, wo_dir, "review_verdict", db_path
        )
        if verdict_raw is None:
            return False, (
                f"independent_review: review-verdict.json not found. "
                f"Run: ds work-order verify {work_order_id}"
            )
        # WO-VERIFY-PROVENANCE: a verdict without a provenance envelope is
        # hand-written or pre-provenance — either way it is not a certified
        # review. The envelope is a tripwire, not a signature: it makes a
        # hand-written verdict detectably different from verify's output. A
        # missing head_commit_sha (project without git) skips only the
        # staleness check — _provenance_staleness handles that case.
        if not verdict_envelope or not verdict_envelope.get("generator"):
            return False, (
                f"independent_review: verdict lacks a provenance envelope "
                f"(hand-written or pre-provenance) — re-run: "
                f"ds work-order verify {work_order_id}"
            )
        _stale = _provenance_staleness(
            verdict_envelope,
            work_order_id=work_order_id,
            conn=conn,
            db_path=db_path,
            run_checks=run_checks,
            not_run=not_run,
        )
        if _stale:
            return False, (
                f"independent_review: verdict is stale — {_stale}. Re-run: "
                f"ds work-order verify {work_order_id}"
            )
        try:
            verdict = _json.loads(verdict_raw)
        except Exception as exc:
            return False, f"independent_review: review-verdict.json is not valid JSON: {exc}"

        # WO d0658106: A VERDICT THAT CONVENED NO LANE IS NOT A REVIEW.
        #
        # 29 seats sat in `canonical/review_lanes.yml` while `convene()` had two callers,
        # its own CLI and its own test. A verdict carried scores and named no lens, so one
        # produced with the whole bench and one produced with the table never opened read
        # identically here. Recording the seats on the verdict is provenance; refusing a
        # verdict that has none is what makes it enforcement.
        #
        # THE ATTESTATION PATH IS EXEMPT, AND KEYED OFF SOMETHING THAT ALREADY MEANS
        # SOMETHING. `ds work-order attest` is a person certifying work that has no
        # machine-traceable evidence -- there is no diff for a lane to be relevant to, so
        # demanding a table would either block attestation or invite convening one nobody
        # read. The exemption tests `certification_basis`, which this gate already trusts
        # and only `attest_work_order` writes; it does NOT test a self-declared marker on
        # the verdict, which anything could set.
        if not verdict_is_operator_attested(verdict):
            _table = verdict.get("round_table") or {}
            if not _table.get("seats"):
                _why = _table.get("unavailable") or (
                    "the verdict carries no round-table section at all, so it predates the"
                    " table or was produced by something that does not convene it"
                )
                return False, (
                    "independent_review: the review convened no lane — "
                    f"{_why}. A verdict with no lens is a score with no provenance."
                    " Re-run: ds work-order verify "
                    f"{work_order_id}"
                )

        if not verdict.get("passed"):
            # Unreviewable verdicts are NOT a certified pass — they indicate no commit
            # evidence was found (WO-REVIEW-TRACEABILITY).  Return a non-blocking failure
            # so close_work_order can decide whether the always-on AC gate compensates.
            # Do NOT hard-block here: close_work_order bypasses this failure when the
            # AC gate passes (unreviewable + passing AC → closes without force).
            if verdict.get("unreviewable"):
                # Always prefix with "independent_review:" so the caller's
                # startswith("independent_review") filter works consistently.
                inner = verdict.get("unreviewable_reason") or (
                    "no commit evidence found; "
                    "review manually or ensure commits carry the WO id / Work-Order: trailer"
                )
                reason = f"independent_review: unreviewable — {inner}"
                return False, reason
            gap_ids = [w.get("work_order_id", "") for w in verdict.get("spawned_work_orders", [])]
            gap_msg = f" Gap WOs: {', '.join(gap_ids)}" if gap_ids else ""
            # AN INCOMPLETE RECORD IS NOT A FAILED REVIEW (WO-VERDICT-PARTIAL-WRITE
            # task 3). A verdict with passed=False but NO summary and NO failure
            # reasons is not a review that failed — it is a review whose record never
            # finished being written. This exact artifact appeared after a verify was
            # killed mid-write, and the gate reported "review failed — no summary",
            # blocking a close on work that had passed. Same corrupt-is-not-absent
            # distinction read_unverified_ledger already makes: say the record is
            # unusable and name the remedy, rather than converting missing
            # information into a verdict against the work.
            from .close_shared import (
                verdict_evidence,
                verdict_execution_note,
                verdict_score_line,
            )

            _summary, _reasons = verdict_evidence(verdict)
            _scores = verdict_score_line(verdict)
            if not _summary and not _reasons:
                return False, (
                    "independent_review: UNREVIEWABLE — the stored verdict says passed=False"
                    " but carries no summary and no failure reasons, which is an incomplete"
                    " record rather than a review that failed (a verify killed mid-write"
                    " leaves exactly this). Re-run: ds work-order"
                    f" verify {work_order_id}"
                )
            _score_msg = f" [{_scores}]" if _scores else ""
            # SHOW AN OBJECTION, not only the narrative. The summary is written by whichever
            # role has prose, and the roles that FAIL (correctness, quality) record
            # `violations` with no summary at all -- so the message quoted the passing
            # role's paragraph and read as "review failed: everything is great".
            # The first FINDING is often a spawned work order (title/description), which
            # carries no objection text -- taking findings[0] blindly printed nothing at
            # all. Take the first entry that actually states a rule or a detail.
            _first = next(
                (f for f in _reasons if isinstance(f, dict) and (f.get("detail") or f.get("rule"))),
                None,
            )
            _objection = ""
            if isinstance(_first, dict):
                _where = ":".join(str(_first[k]) for k in ("file", "line") if _first.get(k))
                _detail = str(_first.get("detail") or _first.get("rule") or "").strip()
                if _detail:
                    _objection = (
                        f" First objection{f' ({_where})' if _where else ''}: {_detail[:300]}"
                    )
            return False, (
                f"independent_review: review failed{_score_msg} — "
                f"{_summary or 'no summary'}.{_objection}{gap_msg}"
                f"{verdict_execution_note(verdict)}"
            )
        return True, ""

    return False, (
        f"{gate_name}: unrecognised gate — close_gates.run_gate_check has no check by that "
        f"name, so it cannot be evaluated. Known gates: {', '.join(sorted(KNOWN_GATES))}. "
        "Correct the name on the work order type, implement the gate, or close with --force "
        "(which is recorded as a bypass)."
    )


def _delivered_state_hint(
    work_order_id: str, project_root: Path | None, db_path: Path | None
) -> str:
    """Name the WO's recorded delivery point vs the current checkout, or "".

    WO-VERIFY-GRADES-DELIVERY task 6. `executable_ac` runs its checks against
    whatever is checked out, so a WO whose work is merged and green can report
    FAILED purely because the tree sits elsewhere — which happened on 2026-08-19
    and produced a wrong root-cause write-up.

    The gate deliberately does NOT check out the recorded commit to fix this: a
    gate that mutates the working tree could destroy uncommitted work, which is a
    far worse failure than an unclear message. What it can do is tell the operator
    exactly where the delivered state is and where they are, so "wrong checkout" is
    self-evident instead of being mistaken for "the work is broken".

    Silent when there is nothing useful to say — no boundary, no git, or the
    checkout already matches. A hint that fires on the happy path is noise.
    """
    try:
        from core.work_orders.delivery_boundary import read_delivery_boundary

        boundary = read_delivery_boundary(work_order_id, db_path=db_path)
        if not boundary:
            return (
                " No delivery boundary was recorded for this work order, so the gate"
                " cannot tell which commit its checks were meant to run against."
            )
        start = boundary.get("start_commit")
        if not isinstance(start, str) or not start:
            return ""
        import subprocess

        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(project_root) if project_root else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        head = (proc.stdout if isinstance(proc.stdout, str) else "").strip()
        if not head or head == start:
            return ""
        return (
            f" This work order began at {start[:8]}; this checkout is at {head[:8]}."
            " The gate does not switch commits for you (that could discard"
            " uncommitted work) — run the checks where the work landed."
        )
    except Exception:
        return ""


def _wo_created_at(conn: Any, work_order_id: str) -> str | None:
    """Return a work order's ISO created_at, or None if unavailable.

    None → the ratified-contract gate treats the WO as grandfathered (never falsely
    blocks close when the row/column is missing, e.g. in a minimal test DB).
    """
    try:
        row = conn.execute(
            "SELECT created_at FROM business_work_orders WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()
    except Exception:
        return None
    return row[0] if row else None


def _read_wo_tasks(conn: Any, work_order_id: str) -> list[dict[str, Any]]:
    """Read tasks for a work order from the live connection.

    Returns a list of dicts with at least ``title`` and ``acceptance_criteria`` keys.
    Works whether or not the ``acceptance_criteria`` column exists.
    """
    has_ac = any(
        r[1] == "acceptance_criteria"
        for r in conn.execute("PRAGMA table_info(business_tasks)").fetchall()
    )
    cols = "task_id, title, description, status" + (", acceptance_criteria" if has_ac else "")
    rows = conn.execute(
        f"SELECT {cols} FROM business_tasks WHERE work_order_id = ? ORDER BY created_at ASC",
        (work_order_id,),
    ).fetchall()
    return [
        {
            # WO b273cc92: carried by the row so a caller can match it against the
            # carry-over record. Without the id the AC gate could only filter on status,
            # and filtering on status is the escape hatch `_check_tasks_done` refuses.
            "task_id": r[0],
            "title": r[1],
            "description": r[2] or "",
            "status": r[3],
            "acceptance_criteria": (r[4] or "") if has_ac else "",
        }
        for r in rows
    ]


def verdict_is_operator_attested(verdict: dict[str, Any]) -> bool:
    """The ONE definition of "a person certified this", applied to a loaded verdict.

    ``ds work-order attest`` records a review verdict with
    ``certification_basis == "operator_attested"`` and ``passed == True`` — an explicit,
    audited human certification.

    BOTH HALVES MATTER, and a second site inside this module originally checked only the
    basis. Two gates exempt attested work: the executable_ac force requirement, and the
    round-table requirement added by WO d0658106. With `passed` dropped, a FAILED
    attestation would have been exempted from the second while still blocked by the
    first — two sites deciding one question, one consulting a subset of the predicates
    the other requires, which is the Gate-integrity seat's own signature. So the
    predicate lives here once and both read it.
    """
    return bool(verdict.get("passed")) and verdict.get("certification_basis") == "operator_attested"


def _is_operator_attested(work_order_id: str, db_path: Path) -> bool:
    """`verdict_is_operator_attested` for a work order whose verdict is not yet loaded."""
    import json as _json

    from core.work_orders.artifacts import get_wo_artifact

    raw = get_wo_artifact(work_order_id, "review_verdict", db_path=db_path)
    if not raw:
        return False
    try:
        verdict = _json.loads(raw)
    except Exception:
        return False
    return verdict_is_operator_attested(verdict)


def _run_ac_gate(
    conn: Any,
    *,
    work_order_id: str,
    db_path: Path,
    stats: dict[str, Any] | None = None,
    run_checks: bool = True,
    not_run: list[str] | None = None,
) -> list[str]:
    """Run all executable checks across a WO's tasks.  Return list of failure reasons.

    The AC gate is always-on regardless of WO type:
    - If there are NO executable checks at all → returns a single failure reason
      (at least one check is required unless ``force=True``).
    - If any checks fail → returns a failure reason per failing check (up to 5).
    - If all checks pass → returns ``[]``.

    ``stats``, when given, is filled with ``{"test_checks_executed": int}`` — how many
    TEST-CHECKs this gate actually RAN. WO-SEPARATE-TEST-RUNNER needs that fact and
    cannot re-derive it: re-running the checks to count them would pay the whole test
    suite twice. The failure-reason list is unchanged, so existing callers are not
    affected by asking.

    ``run_checks=False`` is the non-executing preview (``not_run`` required): no check is run,
    SQL-CHECK included (see ``verify_executor._NOT_RUN_KINDS``), and every registered check is
    summarised into ``not_run``; the returned failures are only the ones that needed no
    execution (an unrecognised check kind, no check at all).
    """
    _require_not_run_sink(run_checks, not_run)
    from core.work_orders.verify import resolve_project_root, run_executable_checks

    tasks = _read_wo_tasks(conn, work_order_id)

    # Rule `carried-work-is-exempt-by-record-never-by-status` (canonical/rules.yml),
    # which this branch is the enforcement of. WO b273cc92.
    #
    # `_check_tasks_done` already exempts a task the carry record moved elsewhere, and
    # keys on the RECORD rather than on status for a stated reason: excluding
    # status='deleted' outright would make deleting a task a way to close a work order
    # with its work undone. This gate read the same rows and ran their criteria anyway.
    #
    # Measured on WO 17466550: three tasks carried to another work order, all three carry
    # records present, `tasks_done` passing -- and `executable_ac` failing on all three of
    # their TEST-CHECKs, naming tests nobody wrote because the work had moved. The close
    # was blocked for work this work order no longer owned, with no remedy but --force.
    #
    # Keyed on the record here too, so deletion never becomes the escape hatch: a task
    # deleted WITHOUT a carry record keeps its criterion and keeps blocking.
    try:
        from core.work_orders.carry_over import carried_task_ids

        carried = carried_task_ids(work_order_id, db_path=db_path)
    except Exception:  # noqa: BLE001 - an unreadable record exempts nothing
        carried = set()
    if carried:
        tasks = [t for t in tasks if t.get("task_id") not in carried]

    if run_checks:
        ac_results = run_executable_checks(
            tasks, db_path, project_root=resolve_project_root(work_order_id, db_path)
        )
    else:
        from core.work_orders.verify_executor import preview_executable_checks

        ac_results = preview_executable_checks(tasks, db_path)

    # Flatten all check results.
    all_checks: list[dict[str, Any]] = []
    for task_checks in ac_results.values():
        all_checks.extend(task_checks)

    if stats is not None:
        # THIS gate is what executes a work order's tests at close time — not the
        # type-specific `all_tests_pass`, which many WO types do not list. Deriving
        # "did anything run here" from the type's gate list produced a FALSE caveat on
        # e3a17189's own clean close: it reported "none ran during verify" moments
        # after this gate had run all three.
        stats["test_checks_executed"] = sum(
            1 for c in all_checks if c.get("kind") == "TEST-CHECK" and c.get("executed")
        )

    if not all_checks:
        # Design-only WOs whose deliverable is an operator-local docstore artifact (a spec, an
        # ADR, a capability map) have no code to executably check. An OPERATOR ATTESTATION
        # (ds work-order attest) is the human certification for such work — an explicit, audited
        # action recorded as a passing operator-attested review verdict. When present, it
        # satisfies executable_ac without force. Un-attested zero-check WOs still require a check
        # or force, preserving the no-false-done guard for code work orders.
        if _is_operator_attested(work_order_id, db_path):
            return []
        return [
            "executable_ac: no executable checks (SQL-CHECK / TEST-CHECK / API-CHECK) found "
            "across all tasks — at least one is required to close without force=True "
            "(or attest the WO if its deliverable is operator-local and has no code to check)"
        ]

    # A check the preview did not run carries ``not_run`` and ``passed: None``. It is neither
    # failed nor passed: it is reported on its own, and only when a sink was supplied. The
    # executing path never sets the key, so its behaviour here is unchanged.
    unrun = [c for c in all_checks if c.get("not_run")]
    if unrun and not_run is not None:
        by_kind: dict[str, int] = {}
        for c in unrun:
            by_kind[str(c.get("kind"))] = by_kind.get(str(c.get("kind")), 0) + 1
        counts = ", ".join(f"{n} {kind}" for kind, n in sorted(by_kind.items()))
        first = "; ".join(repr(c.get("expr", "")) for c in unrun[:3])
        more = f"; ...and {len(unrun) - 3} more" if len(unrun) > 3 else ""
        not_run.append(
            f"executable_ac: {counts} not run -- a non-executing preview starts no subprocess,"
            f" sends no request and evaluates no authored query ({first}{more})"
        )
    failed = [c for c in all_checks if not c.get("passed") and not c.get("not_run")]
    if not failed:
        return []

    reasons: list[str] = []
    for c in failed[:5]:
        kind = c.get("kind", "CHECK")
        expr = c.get("expr", "")
        err = c.get("error") or "check returned falsy"
        reasons.append(f"executable_ac: {kind} {expr!r} FAILED — {err}")
    if len(failed) > 5:
        reasons.append(f"executable_ac: …and {len(failed) - 5} more failed check(s)")
    return reasons


#: A line naming a check kind. Anything else in a symptom is prose.
_CHECK_LINE = _re.compile(r"^([A-Z][A-Z0-9_]*)-CHECK:\s*(.*)$")

#: Check kinds this path can actually evaluate.
_SYMPTOM_KINDS = ("SQL", "TEST")


def _check_originating_symptom(
    symptom: str, db_path: Path, *, project_root: Path | None = None
) -> str | None:
    """Return a failure reason if any executable check in symptom still fails, else None.

    A defect work order's symptom is the root-cause check re-run at close: it must FAIL
    while the defect is present and PASS once fixed, which is what stops the work order
    being marked done before the fix lands.

    TEST-CHECK IS EVALUATED, not skipped. This function iterated lines and `continue`d past
    anything not starting with ``SQL-CHECK:``, so the ``TEST-CHECK`` form that CLAUDE.md and
    the ``--originating-symptom`` help text both advertise was silently skipped and the gate
    returned None -- a pass. Measured 2026-09-08: five defect work orders registered that
    day carried no valid symptom between them, because a CODE defect usually has no
    authority data signature and the only working instrument read the authority. Two carried
    SQL that could never return a truthy value, making them permanently unclosable; three
    carried SQL that already passed, so the gate was ceremony.

    AN UNRECOGNISED CHECK KIND FAILS CLOSED, matching ``run_executable_checks``, which
    already refuses an unknown ``*-CHECK:`` token. This path did the opposite and passed.
    "Unrecognised" means a well-formed ``<KIND>-CHECK:`` line whose kind this path cannot
    run -- ``API-CHECK:`` (real elsewhere, not runnable here) or ``FOO-CHECK:``. A
    MALFORMED token such as ``SQLCHECK:`` or ``SQL_CHECK:`` does not match the line pattern
    at all and is still read as prose, so it passes: verified by calling the pattern rather
    than assumed, after an earlier draft of this docstring claimed those two failed closed.
    Catching a malformed token would need the pattern to guess at intent, and a symptom with
    no recognisable check is already reported as carrying no executable evidence.

    A symptom with NO check line at all still passes, because a code defect may legitimately
    have no executable signature and a fabricated check is worse than none. The caller
    reports that case so a reader can see the close rested on no executable evidence rather
    than assuming it was checked.

    WHICH RUNNER A ``TEST-CHECK`` USES DEPENDS ON ``project_root``, so every caller must pass
    the work order's own repository (``resolve_project_root(...) or source_root``, as the
    criteria gate does). With a root, ``_run_one_test_check`` runs the check with the runner
    the project declares in ``.dream-studio/standards.yml`` (``test.with_target``), or
    pytest when the project declares none or declares pytest, and it REFUSES -- reported
    here as "still failing" -- a project that declares a non-pytest ``test.command`` with no
    ``with_target``. With ``project_root=None`` the standards file is not consulted: the
    check is run with pytest in the process directory, which for a project that declares its
    own runner exits non-zero whatever the code does (measured 2026-12-15: close, and then
    the outcome eval, reopening a work order 0.1 s after a forced close).
    """
    import sqlite3 as _sqlite3

    from core.work_orders.verify_executor import _run_one_test_check

    conn = None
    try:
        for raw_line in symptom.splitlines():
            line = raw_line.strip()
            match = _CHECK_LINE.match(line)
            if match is None:
                continue  # prose
            kind, expr = match.group(1).upper(), match.group(2).strip()
            if kind not in _SYMPTOM_KINDS:
                return (
                    f"originating_symptom: unrecognised check kind {kind + '-CHECK'!r} --"
                    f" this path evaluates {', '.join(k + '-CHECK' for k in _SYMPTOM_KINDS)}."
                    " Refused rather than skipped: a token nobody evaluates is a symptom"
                    " that cannot reproduce anything."
                )
            if kind == "TEST":
                result = _run_one_test_check(expr, project_root)
                if not result.get("passed"):
                    detail = result.get("error") or result.get("result") or "no detail"
                    return (
                        f"originating_symptom: TEST-CHECK still failing — {expr!r}:"
                        f" {str(detail)[:200]}"
                    )
                continue
            if conn is None:
                try:
                    conn = _sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                except Exception as exc:
                    return f"originating_symptom: could not open DB for symptom check: {exc}"
            try:
                row = conn.execute(expr).fetchone()
                val = row[0] if row is not None else None
                if not val:
                    return (
                        f"originating_symptom: SQL-CHECK still failing —"
                        f" {expr!r} returned {val!r}"
                    )
            except Exception as exc:
                return f"originating_symptom: SQL-CHECK error — {exc}"
    finally:
        if conn is not None:
            conn.close()

    return None


def symptom_has_executable_check(symptom: str) -> bool:
    """True when the symptom carries a check this path can run.

    Lets a caller say "this close rested on no executable evidence" instead of leaving a
    prose-only symptom indistinguishable from a satisfied one.
    """
    for raw_line in (symptom or "").splitlines():
        match = _CHECK_LINE.match(raw_line.strip())
        if match is not None and match.group(1).upper() in _SYMPTOM_KINDS:
            return True
    return False


def symptom_check_detail(
    symptom: str,
    db_path: Path,
    *,
    work_order_id: str | None = None,
    project_root: Path | None = None,
    title: str | None = None,
) -> list[dict[str, Any]]:
    """Each SQL-CHECK line with its live result — symptom VISIBILITY at close.

    WO-CI-COMPLETENESS: the audit found symptom SQL could be trivially true
    (``SELECT 1 WHERE EXISTS (...business_projects...)``) and was never shown
    to the operator. Close output now carries every check verbatim with its
    result, plus a ``trivially_true`` flag when the SQL has no FROM clause at
    all (nothing real is being asserted).

    Gap WO ade31afb: when the WO's commit diff is collectable, each entry also
    carries ``diff_related`` — whether ANY table the SQL reads appears in the
    diff text. A symptom asserting only tables the change never touched is the
    decorative-symptom pattern the audit flagged. None = undeterminable (no
    git evidence / no tables in the SQL). Advisory — never changes the gate
    outcome; the blocking re-check stays in ``_check_originating_symptom``.
    """
    import re as _re
    import sqlite3 as _sqlite3

    diff_text: str | None = None
    if work_order_id and project_root is not None:
        try:
            from core.work_orders.verify_git import _collect_git_commits

            diff_text = _collect_git_commits(project_root, work_order_id, title=title)
        except Exception:
            diff_text = None

    details: list[dict[str, Any]] = []
    try:
        conn = _sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except Exception:
        return details
    try:
        for raw_line in symptom.splitlines():
            line = raw_line.strip()
            if not line.upper().startswith("SQL-CHECK:"):
                continue
            sql = line[len("SQL-CHECK:") :].strip()  # noqa: E203
            tables = sorted(
                set(
                    _re.findall(
                        r"\b(?:FROM|JOIN|INTO|UPDATE)\s+([A-Za-z_][A-Za-z0-9_]*)",
                        sql,
                        _re.IGNORECASE,
                    )
                )
            )
            # Word-boundary match (gap WO 681b294e): a naive substring test made
            # table `things` match `somethings`, a filename, or a comment —
            # inflating diff-relatedness into a false reassurance.
            entry: dict[str, Any] = {
                "sql": sql,
                "tables": tables,
                "trivially_true": not tables,
                "diff_related": (
                    any(_re.search(r"\b" + _re.escape(t) + r"\b", diff_text) for t in tables)
                    if (diff_text and tables)
                    else None
                ),
            }
            try:
                row = conn.execute(sql).fetchone()
                entry["value"] = row[0] if row is not None else None
                entry["passed"] = bool(entry["value"])
            except Exception as exc:
                entry["value"] = None
                entry["passed"] = False
                entry["error"] = str(exc)
            details.append(entry)
    finally:
        conn.close()
    return details


def _evaluate_gates(
    conn: Any,
    *,
    pre_gate: str | None,
    post_gate: str | None,
    work_order_id: str,
    project_id: str,
    planning_root: Path,
    db_path: Path | None = None,
) -> list[str]:
    """Run pre+post gate checks (split on ``|``). Return list of failure reasons."""

    failures: list[str] = []
    gates_to_check: list[str] = []
    for raw_gate in (pre_gate, post_gate):
        if raw_gate:
            gates_to_check.extend(raw_gate.split("|"))
    for gate_name in gates_to_check:
        passed, reason = run_gate_check(
            gate_name,
            planning_root=planning_root,
            work_order_id=work_order_id,
            project_id=project_id,
            conn=conn,
            db_path=db_path,
        )
        if not passed:
            failures.append(reason)
    return failures


def gate_outcome(gate: str, failures: list[str], not_run: list[str]) -> dict[str, Any]:
    """One previewed gate as a record: ``fail`` if anything objected, else ``not_run`` if
    any part went unevaluated, else ``pass``.

    A definite failure outranks an unevaluated part: a gate that already objects does not
    become "unknown" because some other part of it could not be checked. And ``not_run``
    outranks ``pass`` for the same reason in reverse: a part nobody evaluated cannot be
    certified by the parts that were.
    """
    if failures:
        status = GATE_FAIL
    elif not_run:
        status = GATE_NOT_RUN
    else:
        status = GATE_PASS
    return {"gate": gate, "status": status, "failures": list(failures), "not_run": list(not_run)}


def _preview_gates(
    conn: Any,
    *,
    pre_gate: str | None,
    post_gate: str | None,
    work_order_id: str,
    project_id: str,
    planning_root: Path,
    db_path: Path | None = None,
    read_planning_dir: bool = True,
) -> list[dict[str, Any]]:
    """``_evaluate_gates`` without executing: one ``gate_outcome`` per named gate."""
    outcomes: list[dict[str, Any]] = []
    for raw_gate in (pre_gate, post_gate):
        for gate_name in (raw_gate or "").split("|"):
            if not gate_name:
                continue
            notes: list[str] = []
            passed, reason = run_gate_check(
                gate_name,
                planning_root=planning_root,
                work_order_id=work_order_id,
                project_id=project_id,
                conn=conn,
                db_path=db_path,
                run_checks=False,
                not_run=notes,
                read_planning_dir=read_planning_dir,
            )
            outcomes.append(gate_outcome(gate_name, [] if passed else [reason], notes))
    return outcomes


def _preview_ac_gate(conn: Any, *, work_order_id: str, db_path: Path) -> dict[str, Any]:
    """``_run_ac_gate`` without executing, as a ``gate_outcome`` named ``executable_ac``."""
    notes: list[str] = []
    failures = _run_ac_gate(
        conn, work_order_id=work_order_id, db_path=db_path, run_checks=False, not_run=notes
    )
    return gate_outcome("executable_ac", failures, notes)


def _carry_db_path(conn: Any) -> Any:
    """The file this connection is attached to, for readers that take a path.

    `_check_tasks_done` receives a live connection, not a path, and the artifact reader
    takes a path. Asking the connection avoids threading a second argument through every
    caller and guarantees the two agree about which database is being judged.
    """
    from pathlib import Path

    for _seq, name, filename in conn.execute("PRAGMA database_list").fetchall():
        if name == "main" and filename:
            return Path(filename)
    return None


def _check_tasks_done(conn: Any, work_order_id: str) -> list[str]:
    """T1: Task-completeness gate — NOTHING LEFT HANGING. A WO with any task that
    is not done (or deliberately cancelled) cannot close without force=True.
    Mirrors mark_task_done's "remaining" predicate (status NOT IN complete|cancelled)
    so the close view agrees with the count surfaced as each task is completed.
    This failure is NOT subject to the independent_review bypass below — it always
    blocks unless forced, and a forced close records it via the gate.bypassed path.
    """
    failures: list[str] = []
    # WO-WO-LIFECYCLE-SURFACE task 3: a task CARRIED to another work order is no longer
    # this work order's outstanding work, and the recorded split is what says so.
    #
    # Deliberately keyed on the RECORD, not on the task's status. `task.deleted` sets
    # status='deleted', and excluding that status outright would make deleting a task a
    # way to close a work order with its work undone -- the exact lie carry-over exists
    # to avoid. No carry record, no exemption: an unrecorded deletion still blocks.
    try:
        from core.work_orders.carry_over import carried_task_ids

        _carried = carried_task_ids(work_order_id, db_path=_carry_db_path(conn))
    except Exception:
        _carried = set()

    _incomplete_tasks = conn.execute(
        "SELECT title, status, task_id FROM business_tasks"
        " WHERE work_order_id = ? AND status NOT IN ('complete', 'cancelled')"
        " ORDER BY created_at ASC",
        (work_order_id,),
    ).fetchall()
    _incomplete_tasks = [row for row in _incomplete_tasks if row[2] not in _carried]
    if _incomplete_tasks:
        _n_incomplete = len(_incomplete_tasks)
        _preview = "; ".join(f"{_t!r} [{_s}]" for _t, _s, _ in _incomplete_tasks[:3])
        _more = f"; …and {_n_incomplete - 3} more" if _n_incomplete > 3 else ""
        failures.append(f"tasks_done: {_n_incomplete} task(s) not marked done — {_preview}{_more}")
    return failures
