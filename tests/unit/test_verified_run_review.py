"""The reviewable task view (work order 5a630ad4): built from the evidence record alone, honest about what it lacks.

Real git workspaces and a real pytest check in temporary folders; nothing reads the operator's home.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from core.verified_runs.approvals import OwnerApprovals
from core.verified_runs.check_runner import pytest_argv, run_check
from core.verified_runs.duplicates import Candidate, DuplicateReport, Flag
from core.verified_runs.evidence import (
    EvidenceStore,
    catalog_payload,
    log_raw_lines,
    observe_capture,
    read_record,
)
from core.verified_runs.isolation import capture, create_run_workspace
from core.verified_runs.contract import ContractReport, Gap
from core.verified_runs.mutation import Effectiveness
from core.verified_runs.pyfunctions import ChangeSet, analyze_capture
from core.verified_runs.review import (
    LIMITS,
    SECTIONS,
    build_view,
    record_review_inputs,
)
from core.verified_runs.spend import entry_from_usage
from core.verified_runs.providers.base import Usage
from core.verified_runs.verdict import (
    Gate,
    decide,
    exception_subject,
    gate_analysis,
    gate_checks,
    gate_claims,
    gate_duplicates,
    gate_evidence,
    gate_provider,
    gate_tree,
)


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return done.stdout.strip()


ADD = "def add(a, b):\n    return a + b\n"
TEST_ADD = "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"


@pytest.fixture
def run(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q", "-b", "main")
    (target / "app.py").write_bytes(b"def add(a, b):\n    return a - b\n")
    _git(target, "add", "-A")
    _git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    ws = create_run_workspace(target, tmp_path / "runs", "r1", target_branch="main")
    (ws.path / "app.py").write_bytes(ADD.encode())
    (ws.path / "test_app.py").write_bytes(TEST_ADD.encode())
    return ws, capture(ws)


def _store(tmp_path: Path) -> EvidenceStore:
    return EvidenceStore(tmp_path / "evidence" / "evidence.jsonl")


def _full_record(tmp_path, ws, cap, *, claim_checks=("c1",), usage=None, extra=None):
    store = _store(tmp_path)
    store.append("request", {"prompt": "make add add two numbers"})
    store.append("criteria", ["add(1, 2) == 3"])
    store.append(
        "provider",
        {
            "name": "claude_code",
            "version": "2.1.331",
            "model": "m",
            "permission_mode": "default",
            "isolation": "docker-no-mount",
        },
    )
    store.append(
        "provider",
        {
            "name": "claude_code",
            "stop_reason": "completed",
            "detail": "",
            "attempt": 1,
            "isolation": "docker-no-mount",
        },
    )
    log_raw_lines(store, ["{}"])
    store.append("capture", observe_capture(ws, cap))
    store.append(
        "usage",
        usage or entry_from_usage("t1", 1, Usage(input_tokens=10, output_tokens=5)).as_payload(),
    )
    store.append("catalog", catalog_payload(None))
    check = run_check(
        ws.path,
        pytest_argv("test_app.py"),
        "c1",
        cap.tree_hash,
        covers=["app.py::add"],
        purpose="add adds",
    )
    store.append("check", check)
    digest = {f["path"]: f["sha256"] for f in observe_capture(ws, cap)["changed_files"]}["app.py"]
    store.append(
        "claim",
        {
            "claim_id": "k1",
            "text": "add now adds",
            "files": [{"path": "app.py", "sha256": digest}],
            "checks": list(claim_checks),
        },
    )
    for kind, payload in extra or []:
        store.append(kind, payload)
    return store


def _record_inputs(store, ws, cap, duplicates=None, contracts=None, attempt=1):
    record = read_record(store.path)
    changes = analyze_capture(ws, cap)
    dup = duplicates if duplicates is not None else DuplicateReport("CLEAR", "abc123")
    verdict = decide(
        [
            gate_provider(record),
            gate_tree(record, cap.tree_hash),
            gate_checks(record),
            gate_claims(record),
            gate_analysis(changes),
            gate_duplicates(dup),
            gate_evidence(record),
        ],
        cap.tree_hash,
        "r1",
    )
    record_review_inputs(
        store,
        attempt,
        verdict=verdict,
        duplicates=dup,
        contracts=contracts if contracts is not None else ContractReport(checked=["app.py::add"]),
        effectiveness=[Effectiveness("app.py::add", "effective", 3, 3)],
        changes=changes,
    )
    return verdict


# ---- a complete run ---------------------------------------------------------------------------------------------


def test_a_complete_run_shows_every_section_the_brief_asks_for(tmp_path, run):
    ws, cap = run
    store = _full_record(tmp_path, ws, cap)
    verdict = _record_inputs(store, ws, cap)
    view = build_view(read_record(store.path))
    text = view.render()
    assert view.run_status == "complete" and verdict.outcome == "PASS"
    assert view.request == "make add add two numbers"
    assert view.provider["isolation"] == "docker-no-mount"
    assert "isolation=docker-no-mount" in text
    assert [f["path"] for f in view.changed_files] == ["app.py", "test_app.py"]
    assert "functions changed: app.py::add" in text
    assert "functions added: test_app.py::test_add" in text
    assert "PASS c1: " in text and "exit 0" in text
    assert view.unresolved_claims == []
    assert "VERIFIED: add now adds" in text
    assert f"PASS for tree {cap.tree_hash}" in text
    for heading in (
        "REQUESTED",
        "CHANGED FILES",
        "DUPLICATE CANDIDATES",
        "CONTRACT",
        "TESTS RUN",
        "CLAIMS",
        "APPROVALS",
        "ATTEMPTS",
        "SPEND",
        "VERDICT",
        "THIS VIEW DOES NOT SHOW",
    ):
        assert heading in text, heading


def test_the_view_needs_the_record_and_nothing_else(tmp_path, run):
    ws, cap = run
    store = _full_record(tmp_path, ws, cap)
    _record_inputs(store, ws, cap)
    kept = tmp_path / "kept.jsonl"
    shutil.copy(store.path, kept)
    shutil.copy(store.path.with_name("raw-events.jsonl"), tmp_path / "raw-events.jsonl")
    shutil.rmtree(ws.path, ignore_errors=True)
    view = build_view(read_record(kept))
    assert view.sections["verdict"]["outcome"] == "PASS"
    assert view.changed_files and view.checks and view.claims


def test_a_view_over_a_run_with_no_recorded_verdict_says_it_is_unverified(tmp_path, run):
    ws, cap = run
    store = _full_record(tmp_path, ws, cap)
    text = build_view(read_record(store.path)).render()
    assert "not recorded: this run is unverified" in text
    assert "function-level analysis: not recorded" in text
    assert "DUPLICATE CANDIDATES\n  not recorded" in text


# ---- what is unresolved ------------------------------------------------------------------------------------------


def test_a_claim_with_no_verification_linked_is_listed_as_unresolved_with_its_reason(tmp_path, run):
    ws, cap = run
    store = _full_record(tmp_path, ws, cap, claim_checks=())
    _record_inputs(store, ws, cap)
    view = build_view(read_record(store.path))
    assert [c["status"] for c in view.unresolved_claims] == ["unverified"]
    text = view.render()
    assert "UNVERIFIED: add now adds" in text and "no verification result is linked" in text
    assert "  claims: unverified: " in text
    assert view.sections["verdict"]["outcome"] == "UNVERIFIED"


def test_a_check_that_ran_on_another_tree_is_called_out(tmp_path, run):
    ws, cap = run
    other = run_check(ws.path, pytest_argv("test_app.py"), "c9", cap.tree_hash)
    other["tree_hash"] = "e" * 40
    store = _full_record(tmp_path, ws, cap, extra=[("check", other)])
    assert (
        "ran against a different tree than the one captured"
        in build_view(read_record(store.path)).render()
    )


def test_duplicate_candidates_and_an_owner_override_are_shown(tmp_path, run):
    ws, cap = run
    store = _full_record(tmp_path, ws, cap)
    info = analyze_capture(ws, cap).added[0]
    cand = Candidate("core/util.py", "plus", 3, 4, "abc", 1.0, "exact", "same normalized body")
    dup = DuplicateReport(
        "RESOLVED",
        "abc123",
        flags=[Flag(info, [cand], "overridden", "owner approved")],
        overrides=["app.py::add"],
        rejected=["app.py::other: reason too short"],
    )
    _record_inputs(store, ws, cap, duplicates=dup)
    text = build_view(read_record(store.path)).render()
    assert "exact 1.0  core/util.py::plus  same normalized body" in text
    assert "owner override: app.py::add" in text
    assert "refused: app.py::other: reason too short" in text
    approvals = [a["what"] for a in build_view(read_record(store.path)).approvals]
    assert "duplicate override: app.py::add" in approvals


def test_a_contract_gap_and_an_unkilled_test_are_shown(tmp_path, run):
    ws, cap = run
    store = _full_record(tmp_path, ws, cap)
    gap = ContractReport(gaps=[Gap("app.py::add", "contract", "no contract supplied")])
    _record_inputs(store, ws, cap, contracts=gap)
    record_review_inputs(
        store, 1, effectiveness=[Effectiveness("app.py::add", "ineffective", 0, 4, ["m1"], "")]
    )
    text = build_view(read_record(store.path)).render()
    assert "gap: app.py::add [contract] no contract supplied" in text
    assert "tests for app.py::add: ineffective (0/4 breakages caught)" in text


def test_a_gate_exception_the_owner_approved_is_shown_as_an_approval_and_as_waived(tmp_path, run):
    ws, cap = run
    store = _full_record(tmp_path, ws, cap, claim_checks=())
    owner = OwnerApprovals(tmp_path / "home")
    gate = Gate("claims", "unverified", "no verification linked", True)
    approval = owner.approve(exception_subject("r1", "claims", cap.tree_hash))
    verdict = decide([gate], cap.tree_hash, "r1", exceptions={"claims": approval}, approvals=owner)
    record_review_inputs(store, 1, verdict=verdict)
    view = build_view(read_record(store.path))
    assert {"what": "gate exception used: claims"} in view.approvals
    assert "claims: waived by the owner" in view.render()


# ---- attempts and stops ------------------------------------------------------------------------------------------


def test_attempts_and_the_reason_a_task_stopped_are_listed(tmp_path, run):
    ws, cap = run
    store = _full_record(
        tmp_path,
        ws,
        cap,
        extra=[
            (
                "provider",
                {"name": "claude_code", "stop_reason": "completed", "detail": "", "attempt": 2},
            ),
            ("note", {"attempt": 1, "verdict": "FAIL", "stop_reason": "completed"}),
            ("note", {"attempt": 2, "verdict": "UNVERIFIED", "stop_reason": "completed"}),
            (
                "provider",
                {
                    "name": "claude_code",
                    "stop_reason": "retry_limit",
                    "detail": "2 attempt(s) made and none passed",
                },
            ),
        ],
    )
    view = build_view(read_record(store.path))
    assert [(a["attempt"], a.get("verdict")) for a in view.attempts] == [
        (1, "FAIL"),
        (2, "UNVERIFIED"),
    ]
    assert view.stop["stop_reason"] == "retry_limit"
    assert "STOPPED: retry_limit: 2 attempt(s) made and none passed" in view.render()


# ---- spend -------------------------------------------------------------------------------------------------------


def test_spend_keeps_billed_measured_and_estimated_apart_and_says_how_much_is_known(tmp_path, run):
    ws, cap = run
    usage = Usage(input_tokens=10, output_tokens=5, reported_cost_usd=0.002, cost_basis="list")
    store = _full_record(
        tmp_path,
        ws,
        cap,
        usage=entry_from_usage("t1", 1, usage).as_payload(),
        extra=[("usage", entry_from_usage("t1", 2, Usage()).as_payload())],
    )
    spend = build_view(read_record(store.path)).spend
    assert (
        spend["measured_tokens"] == 15
        and spend["estimated_usd"] == 0.002
        and spend["billed_usd"] is None
    )
    assert spend["lines"] == [
        "measured tokens: 15 (known for 1 of 2)",
        "estimated usd: 0.002 (known for 1 of 2)",
        "billed usd: unknown (known for 0 of 2)",
    ]
    assert spend["bases"] == ["provider list price"]
    assert not any("total" in key for key in spend)


# ---- the record's own integrity ----------------------------------------------------------------------------------


def test_a_tampered_record_is_shown_as_such_and_its_contents_are_not_called_evidence(tmp_path, run):
    ws, cap = run
    store = _full_record(tmp_path, ws, cap)
    _record_inputs(store, ws, cap)
    raw = store.path.read_text(encoding="utf-8").replace('"add now adds"', '"add now adds a lot"')
    store.path.write_text(raw, encoding="utf-8")
    view = build_view(read_record(store.path))
    text = view.render()
    assert view.run_status == "tampered"
    assert "RUN TAMPERED" in text and "Nothing below is evidence" in text


def test_a_raw_event_log_changed_after_it_was_hashed_is_reported(tmp_path, run):
    ws, cap = run
    store = _full_record(tmp_path, ws, cap)
    store.path.with_name("raw-events.jsonl").write_text('{"x": 1}\n', encoding="utf-8")
    view = build_view(read_record(store.path))
    assert view.event_log and "not the one the record hashed" in view.event_log
    assert "raw event log: " in view.render()


def test_an_incomplete_record_names_what_is_missing(tmp_path):
    store = _store(tmp_path)
    store.append("request", {"prompt": "x"})
    view = build_view(read_record(store.path))
    assert view.run_status == "incomplete" and "capture" in view.missing_kinds
    assert "record is missing:" in view.render()


# ---- what the view claims ----------------------------------------------------------------------------------------


def test_the_view_states_its_limits_and_never_calls_the_code_correct(tmp_path, run):
    ws, cap = run
    store = _full_record(tmp_path, ws, cap)
    _record_inputs(store, ws, cap)
    text = build_view(read_record(store.path)).render()
    for limit in LIMITS:
        assert limit in text
    before_limits = text.split("THIS VIEW DOES NOT SHOW")[0].lower()
    assert "correct" not in before_limits and "proves" not in before_limits


def test_the_json_form_carries_the_same_unresolved_claims(tmp_path, run):
    import json

    ws, cap = run
    store = _full_record(tmp_path, ws, cap, claim_checks=())
    data = json.loads(build_view(read_record(store.path)).to_json())
    assert [c["claim_id"] for c in data["unresolved_claims"]] == ["k1"]
    assert set(SECTIONS) <= set(data["sections"])


def test_a_payload_that_is_not_an_object_does_not_break_the_view(tmp_path, run):
    ws, cap = run
    store = _full_record(tmp_path, ws, cap, extra=[("note", "free text"), ("approval", ["odd"])])
    assert build_view(read_record(store.path)).run_status == "complete"
