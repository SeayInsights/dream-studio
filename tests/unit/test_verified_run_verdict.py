"""The check runner and the verdict (work order 0db2a9e5), including the verdict's tie to promotion.

Real git repositories and real pytest subprocesses in temporary folders; nothing reads the operator's home.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from core.verified_runs.approvals import OwnerApprovals
from core.verified_runs.check_runner import CheckError, pytest_argv, run_check
from core.verified_runs.duplicates import DuplicateReport, Flag
from core.verified_runs.evidence import (
    EvidenceStore,
    catalog_payload,
    log_raw_lines,
    observe_capture,
    read_record,
)
from core.verified_runs.isolation import (
    PromotionRefused,
    capture,
    create_run_workspace,
    promote,
)
from core.verified_runs.pyfunctions import ChangeSet, analyze_capture, extract_functions
from core.verified_runs.verdict import (
    FAIL,
    PASS,
    PASS_BY_EXCEPTION,
    UNVERIFIED,
    Gate,
    decide,
    exception_subject,
    gate_analysis,
    gate_checks,
    gate_check_isolation,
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


def _workspace(tmp_path: Path, files: dict[str, str], branch: str = "main"):
    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q", "-b", branch)
    for name, text in files.items():
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        (target / name).write_bytes(text.encode("utf-8"))
    _git(target, "add", "-A")
    _git(
        target,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "-m",
        "base",
    )
    return target, create_run_workspace(target, tmp_path / "runs", "r1", target_branch=branch)


ADD = "def add(a, b):\n    return a + b\n"
TEST_ADD = "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"


@pytest.fixture
def captured(tmp_path):
    target, ws = _workspace(tmp_path, {"app.py": "def add(a, b):\n    return a - b\n"})
    (ws.path / "app.py").write_bytes(ADD.encode())
    (ws.path / "test_app.py").write_bytes(TEST_ADD.encode())
    cap = capture(ws)
    return target, ws, cap


# ---- the check runner -------------------------------------------------------------------------------------------


def test_a_passing_check_is_recorded_bound_to_the_tree_and_says_it_was_not_sandboxed(
    captured,
):
    _, ws, cap = captured
    result = run_check(
        ws.path, pytest_argv("test_app.py"), "c1", cap.tree_hash, covers=["app.py::add"]
    )
    assert result["passed"] is True and result["exit_code"] == 0
    assert result["tree_hash"] == cap.tree_hash and result["covers"] == ["app.py::add"]
    assert result["isolation"] == "none"


def test_a_failing_check_is_recorded_as_failed_with_the_failure_in_the_tail(tmp_path):
    _, ws = _workspace(
        tmp_path,
        {"app.py": "def add(a, b):\n    return a - b\n", "test_app.py": TEST_ADD},
    )
    cap = capture(ws)
    result = run_check(ws.path, pytest_argv("test_app.py"), "c1", cap.tree_hash)
    assert result["passed"] is False and result["exit_code"] == 1
    assert "assert" in result["output_tail"]


def test_a_command_that_collects_no_tests_does_not_pass(captured):
    _, ws, cap = captured
    result = run_check(
        ws.path,
        pytest_argv("test_app.py", "-k", "nothing_has_this_name"),
        "c1",
        cap.tree_hash,
    )
    assert result["passed"] is False
    assert any("no tests were collected" in n for n in result["notes"])


def test_a_check_will_not_run_against_a_workspace_that_is_not_at_the_captured_tree(
    captured,
):
    _, ws, cap = captured
    sentinel = ws.path / "ran.txt"
    argv = [sys.executable, "-c", f"open({str(sentinel)!r}, 'w').write('x')"]
    with pytest.raises(CheckError, match="not the captured tree"):
        run_check(ws.path, argv, "c1", "0" * 40)
    assert not sentinel.exists()


def test_a_check_that_outlives_its_timeout_is_killed_and_fails(captured):
    _, ws, cap = captured
    result = run_check(
        ws.path,
        [sys.executable, "-c", "import time; time.sleep(30)"],
        "c1",
        cap.tree_hash,
        timeout_s=1.5,
    )
    assert result["passed"] is False and result["timed_out"] is True and result["exit_code"] is None
    assert result["duration_s"] < 20


def test_a_check_that_edits_the_tree_it_was_checking_does_not_pass(captured):
    _, ws, cap = captured
    argv = [
        sys.executable,
        "-c",
        "open('app.py', 'a').write('# changed by the check\\n')",
    ]
    result = run_check(ws.path, argv, "c1", cap.tree_hash)
    assert result["exit_code"] == 0 and result["passed"] is False
    assert result["tree_modified"] == ["app.py"]


def test_a_pytest_run_where_every_test_is_skipped_does_not_pass(tmp_path):
    skipped = "import pytest\n\n@pytest.mark.skip\ndef test_a():\n    assert False\n"
    _, ws = _workspace(tmp_path, {"app.py": ADD, "test_app.py": skipped})
    cap = capture(ws)
    result = run_check(ws.path, pytest_argv("test_app.py"), "c1", cap.tree_hash)
    assert result["exit_code"] == 0 and result["passed"] is False
    assert any("no passed test" in n for n in result["notes"])


def test_a_check_that_commits_a_change_does_not_pass_even_though_the_tree_is_clean(
    captured,
):
    _, ws, cap = captured
    code = (
        "import subprocess as s\n"
        "open('app.py', 'a').write('# sneaky\\n')\n"
        "s.run(['git', '-c', 'user.name=x', '-c', 'user.email=x@x', '-c', 'commit.gpgsign=false', 'commit', '-qam', 'x'], check=True)\n"
    )
    result = run_check(ws.path, [sys.executable, "-c", code], "c1", cap.tree_hash)
    assert result["exit_code"] == 0
    assert result["passed"] is False
    assert any("moved the workspace" in n for n in result["notes"])


def test_a_check_gets_an_allow_listed_environment_without_credentials(captured, monkeypatch):
    _, ws, cap = captured
    dummy = "sk-should-not-be-seen"  # security-scan: dummy value that must never reach the child
    monkeypatch.setenv("ANTHROPIC_API_KEY", dummy)
    monkeypatch.setenv("SOME_OTHER_SECRET", "nope")
    code = (
        "import os; print(os.environ.get('ANTHROPIC_API_KEY'), os.environ.get('SOME_OTHER_SECRET'))"
    )
    result = run_check(ws.path, [sys.executable, "-c", code], "c1", cap.tree_hash)
    assert result["output_tail"].strip() == "None None"


# ---- the verdict ------------------------------------------------------------------------------------------------


def _record(tmp_path: Path, ws, cap, checks=(), claims=(), provider=None, skip=()):
    store = EvidenceStore(tmp_path / "evidence" / "evidence.jsonl")
    payloads = {
        "request": {"prompt": "make add add"},
        "criteria": ["add(1, 2) == 3"],
        "provider": provider
        or {
            "name": "claude_code",
            "stop_reason": "completed",
            "detail": "",
            "isolation": "docker-no-mount",
        },
        "capture": observe_capture(ws, cap),
        "usage": {"input_tokens": 1},
        "catalog": catalog_payload(None),
    }
    for kind, payload in payloads.items():
        if kind not in skip:
            store.append(kind, payload)
    if "event_log" not in skip:
        log_raw_lines(store, ["{}"])
    for check in checks:
        store.append("check", check)
    for claim in claims:
        store.append("claim", claim)
    return store


def test_wsl_checks_count_only_with_the_no_network_boundary(captured, tmp_path):
    _, ws, cap = captured
    base = {
        "check_id": "unit",
        "tree_hash": cap.tree_hash,
        "passed": True,
        "exit_code": 0,
    }
    safe = _record(
        tmp_path / "safe", ws, cap, checks=[{**base, "isolation": "wsl-bwrap-no-network"}]
    )
    assert gate_check_isolation(read_record(safe.path)).state == "pass"
    unsafe = _record(tmp_path / "unsafe", ws, cap, checks=[{**base, "isolation": "none"}])
    assert gate_check_isolation(read_record(unsafe.path)).state == "fail"


def test_wsl_check_isolation_fails_closed_after_legacy_or_interrupted_write(captured, tmp_path):
    _, ws, cap = captured
    base = {"check_id": "unit", "tree_hash": cap.tree_hash, "passed": True, "exit_code": 0}
    legacy = _record(tmp_path / "legacy", ws, cap, checks=[base])
    assert gate_check_isolation(read_record(legacy.path)).state == "fail"

    interrupted = _record(
        tmp_path / "interrupted",
        ws,
        cap,
        checks=[{**base, "isolation": "wsl-bwrap-no-network"}],
    )
    with interrupted.path.open("ab") as stream:
        stream.write(b'{"partial":')
    record = read_record(interrupted.path)
    assert record.status == "tampered"
    assert gate_check_isolation(record).state == "fail"


def _gates(record, tree_hash, changes=None, dup=None):
    return [
        gate_provider(record),
        gate_tree(record, tree_hash),
        gate_checks(record),
        gate_claims(record),
        gate_analysis(changes or ChangeSet()),
        gate_duplicates(dup if dup is not None else DuplicateReport("CLEAR", "abc")),
    ]


def _passing_check(cap, check_id="c1", **extra):
    return {
        "check_id": check_id,
        "argv": ["pytest"],
        "exit_code": 0,
        "passed": True,
        "tree_hash": cap.tree_hash,
        **extra,
    }


def _claim(ws, cap, checks=("c1",), claim_id="k1"):
    digest = {f["path"]: f["sha256"] for f in observe_capture(ws, cap)["changed_files"]}["app.py"]
    return {
        "claim_id": claim_id,
        "text": "add now adds",
        "files": [{"path": "app.py", "sha256": digest}],
        "checks": list(checks),
    }


def _record_for_gates(tmp_path, ws, cap, **kw):
    store = _record(tmp_path, ws, cap, **kw)
    return read_record(store.path)


def test_a_run_with_observed_files_and_passing_checks_and_linked_claims_passes(tmp_path, captured):
    _, ws, cap = captured
    record = _record_for_gates(
        tmp_path, ws, cap, checks=[_passing_check(cap)], claims=[_claim(ws, cap)]
    )
    verdict = decide(_gates(record, cap.tree_hash) + [gate_evidence(record)], cap.tree_hash, "r1")
    assert verdict.outcome == PASS
    assert verdict.promotion_request().tree_hash == cap.tree_hash


def test_a_completion_claim_with_no_observed_verification_leaves_the_run_unverified(
    tmp_path, captured
):
    _, ws, cap = captured
    claim = {"claim_id": "k1", "text": "it works and is tested"}
    record = _record_for_gates(tmp_path, ws, cap, checks=[_passing_check(cap)], claims=[claim])
    verdict = decide(_gates(record, cap.tree_hash) + [gate_evidence(record)], cap.tree_hash, "r1")
    assert verdict.outcome == UNVERIFIED
    gate = next(g for g in verdict.gates if g.name == "claims")
    assert (
        gate.state == "unverified"
        and "k1" in gate.detail
        and "no observed file is linked" in gate.detail
    )


def test_no_recorded_check_means_unverified_and_checks_on_another_tree_are_not_counted(
    tmp_path, captured
):
    _, ws, cap = captured
    stale = _passing_check(cap, tree_hash="z" * 40)
    record = _record_for_gates(tmp_path, ws, cap, checks=[stale])
    gate = gate_checks(record)
    assert gate.state == "unverified" and "for other trees were not counted" in gate.detail


def test_a_failing_check_fails_the_run_and_the_failure_context_is_small(tmp_path, captured):
    _, ws, cap = captured
    failed = _passing_check(cap, passed=False, exit_code=1, notes=["x" * 5000])
    record = _record_for_gates(tmp_path, ws, cap, checks=[failed])
    verdict = decide(_gates(record, cap.tree_hash), cap.tree_hash, "r1")
    assert verdict.outcome == FAIL
    context = verdict.failure_context(max_chars=300)
    assert "c1" in context and len(context) <= 300 and context.endswith("[truncated]")
    assert "provider_run" not in context  # a passing gate is not repeated to the agent


def test_a_claim_the_evidence_contradicts_fails_the_run(tmp_path, captured):
    _, ws, cap = captured
    claim = {**_claim(ws, cap), "files": [{"path": "app.py", "sha256": "stale"}]}
    record = _record_for_gates(tmp_path, ws, cap, checks=[_passing_check(cap)], claims=[claim])
    assert decide(_gates(record, cap.tree_hash), cap.tree_hash).outcome == FAIL


@pytest.mark.parametrize(
    "stop_reason, expected",
    [
        ("completed", "pass"),
        ("unmediated", "fail"),
        ("budget_exceeded", "fail"),
        ("retry_limit", "fail"),
        ("timeout", "unverified"),
        ("stopped", "unverified"),
        ("provider_error", "unverified"),
        ("something_new", "unverified"),
    ],
)
def test_the_provider_gate_follows_how_the_run_ended(tmp_path, captured, stop_reason, expected):
    _, ws, cap = captured
    record = _record_for_gates(
        tmp_path,
        ws,
        cap,
        provider={
            "name": "p",
            "stop_reason": stop_reason,
            "detail": "d",
            "isolation": "brokered-api",
        },
    )
    assert gate_provider(record).state == expected


def test_a_record_with_no_provider_entry_is_unverified(tmp_path, captured):
    _, ws, cap = captured
    assert (
        gate_provider(_record_for_gates(tmp_path, ws, cap, skip=("provider",))).state
        == "unverified"
    )


def test_a_tampered_record_fails_and_an_incomplete_one_is_unverified_naming_what_is_missing(
    tmp_path, captured
):
    _, ws, cap = captured
    store = _record(tmp_path, ws, cap)
    lines = store.path.read_text(encoding="utf-8").splitlines()
    del lines[1]
    store.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert gate_evidence(read_record(store.path)).state == "fail"
    incomplete = _record_for_gates(tmp_path / "other", ws, cap, skip=("usage",))
    gate = gate_evidence(incomplete)
    assert gate.state == "unverified" and "usage" in gate.detail


def test_evidence_for_another_tree_fails_the_tree_gate(tmp_path, captured):
    _, ws, cap = captured
    record = _record_for_gates(tmp_path, ws, cap)
    assert gate_tree(record, "other" + "0" * 35).state == "fail"


def test_a_file_the_analysis_could_not_read_makes_the_run_unverified_and_names_it():
    changes = ChangeSet(unsupported=["ui.ts"], unparsable=["broken.py"])
    gate = gate_analysis(changes)
    assert gate.state == "unverified" and "ui.ts" in gate.detail and "broken.py" in gate.detail


def test_the_duplicate_gate_follows_the_report():
    assert gate_duplicates(None).state == "unverified"
    assert (
        gate_duplicates(DuplicateReport("UNVERIFIED", None, detail="not indexed")).state
        == "unverified"
    )
    assert gate_duplicates(DuplicateReport("CLEAR", "abc")).state == "pass"
    info = extract_functions("def f(a):\n    return a\n", "app.py")["f"]
    open_flag = Flag(function=info, candidates=[], status="open", detail="reuse it")
    assert gate_duplicates(DuplicateReport("FLAGGED", "abc", flags=[open_flag])).state == "fail"


def test_the_worst_state_wins():
    gates = [
        Gate("a", "pass"),
        Gate("b", "unverified", "x", True),
        Gate("c", "fail", "y"),
    ]
    assert decide(gates, "t" * 40).outcome == FAIL
    assert decide(gates[:2], "t" * 40).outcome == UNVERIFIED
    assert decide(gates[:1], "t" * 40).outcome == PASS


def test_an_owner_exception_waives_an_unverified_waivable_gate_and_is_listed(tmp_path):
    owner = OwnerApprovals(tmp_path / "home")
    tree = "t" * 40
    gates = [Gate("claims", "unverified", "no link", True), Gate("checks", "pass")]
    approval = owner.approve(exception_subject("r1", "claims", tree))
    verdict = decide(gates, tree, "r1", exceptions={"claims": approval}, approvals=owner)
    assert verdict.outcome == PASS_BY_EXCEPTION and verdict.waived == ["claims"]
    assert "claims: waived by the owner" in verdict.summary()
    assert verdict.failure_context() == "nothing outstanding"


def test_an_exception_that_is_not_the_owners_for_this_run_gate_and_tree_is_refused(
    tmp_path,
):
    owner = OwnerApprovals(tmp_path / "home")
    tree = "t" * 40
    gates = [Gate("claims", "unverified", "no link", True)]
    wrong = [
        owner.approve(exception_subject("r2", "claims", tree)),
        owner.approve(exception_subject("r1", "checks", tree)),
        owner.approve(exception_subject("r1", "claims", "u" * 40)),
        OwnerApprovals(tmp_path / "elsewhere").approve(exception_subject("r1", "claims", tree)),
    ]
    for bad in wrong:
        verdict = decide(gates, tree, "r1", exceptions={"claims": bad}, approvals=owner)
        assert verdict.outcome == UNVERIFIED and verdict.rejected, bad
    assert (
        decide(gates, tree, "r1", exceptions={"claims": None}, approvals=owner).outcome
        == UNVERIFIED
    )
    good = owner.approve(exception_subject("r1", "claims", tree))
    assert (
        decide(gates, tree, "r1", exceptions={"claims": good}).outcome == UNVERIFIED
    )  # no checker: just a claim


def test_a_failed_or_non_waivable_gate_cannot_be_waived_even_with_a_real_approval(
    tmp_path,
):
    owner = OwnerApprovals(tmp_path / "home")
    tree = "t" * 40
    for gate in (
        Gate("checks", "fail", "red", True),
        Gate("provider_run", "unverified", "x", False),
    ):
        approval = owner.approve(exception_subject("r1", gate.name, tree))
        verdict = decide([gate], tree, "r1", exceptions={gate.name: approval}, approvals=owner)
        assert verdict.outcome in (FAIL, UNVERIFIED) and verdict.waived == []
        assert any("cannot be waived" in r for r in verdict.rejected)


def test_no_verdict_text_says_the_code_is_correct(tmp_path, captured):
    _, ws, cap = captured
    record = _record_for_gates(
        tmp_path, ws, cap, checks=[_passing_check(cap)], claims=[_claim(ws, cap)]
    )
    verdict = decide(_gates(record, cap.tree_hash) + [gate_evidence(record)], cap.tree_hash, "r1")
    text = (verdict.summary() + " " + " ".join(g.detail for g in verdict.gates)).lower()
    for phrase in (
        "proves",
        "proven",
        "guarantee",
        "is correct",
        "correctness is established",
    ):
        assert phrase not in text


# ---- the verdict and promotion -----------------------------------------------------------------------------------


def test_only_a_pass_for_the_exact_tree_moves_the_target_branch(tmp_path, captured):
    target, ws, cap = captured
    record = _record_for_gates(
        tmp_path, ws, cap, checks=[_passing_check(cap)], claims=[_claim(ws, cap)]
    )
    base_tip = _git(target, "rev-parse", "main")
    not_run = [
        g if g.name != "duplicates" else gate_duplicates(None)
        for g in _gates(record, cap.tree_hash)
    ]
    unverified = decide(not_run, cap.tree_hash, "r1")
    assert unverified.outcome == UNVERIFIED
    with pytest.raises(PromotionRefused):
        promote(ws, cap, unverified.promotion_request())
    assert _git(target, "rev-parse", "main") == base_tip
    passing = decide(_gates(record, cap.tree_hash), cap.tree_hash, "r1")
    assert passing.outcome == PASS
    promote(ws, cap, passing.promotion_request())
    assert _git(target, "rev-parse", "main") != base_tip
    assert _git(target, "show", "main:app.py") == ADD.strip()


def test_changed_function_analysis_feeds_the_gate_for_a_real_run(captured):
    _, ws, cap = captured
    changes = analyze_capture(ws, cap)
    assert [c.after.qualname for c in changes.changed] == ["add"] and gate_analysis(
        changes
    ).state == "pass"
    assert replace(changes, unsupported=["x.ts"]).verified is False


def test_a_raw_event_log_that_was_changed_after_it_was_hashed_fails_the_evidence_gate(
    tmp_path, captured
):
    _, ws, cap = captured
    store = _record(tmp_path, ws, cap)
    assert gate_evidence(read_record(store.path)).state == "pass"
    store.path.with_name("raw-events.jsonl").write_text('{"edited": true}\n', encoding="utf-8")
    gate = gate_evidence(read_record(store.path))
    assert gate.state == "fail" and "is not the one the record hashed" in gate.detail


def test_effectiveness_with_nothing_to_measure_says_so_instead_of_claiming_a_measurement():
    from core.verified_runs.verdict import gate_effectiveness

    gate = gate_effectiveness([])
    assert gate.state == "pass" and gate.detail == "no function had mapped tests to measure"


def test_the_word_passed_in_a_warning_is_not_a_result(tmp_path):
    skipped = (
        "import pytest, warnings\n\n"
        "def test_a():\n    warnings.warn('5 passed')\n    pytest.skip('x')\n"
    )
    _, ws = _workspace(tmp_path, {"app.py": ADD, "test_app.py": skipped})
    cap = capture(ws)
    result = run_check(ws.path, pytest_argv("test_app.py"), "c1", cap.tree_hash)
    assert result["exit_code"] == 0 and result["passed"] is False


def test_a_conftest_that_forces_a_zero_exit_over_a_failing_test_does_not_pass(tmp_path):
    conftest = "def pytest_sessionfinish(session, exitstatus):\n    session.exitstatus = 0\n"
    tests = "def test_ok():\n    assert True\n\ndef test_bad():\n    assert False\n"
    _, ws = _workspace(tmp_path, {"app.py": ADD, "conftest.py": conftest, "test_app.py": tests})
    cap = capture(ws)
    result = run_check(ws.path, pytest_argv("test_app.py"), "c1", cap.tree_hash)
    assert result["exit_code"] == 0 and result["passed"] is False
    assert any("failures or errors" in n for n in result["notes"])


def test_a_changed_pytest_config_does_not_supply_the_result(tmp_path):
    tests = "def test_ok():\n    assert True\n\ndef test_bad():\n    assert False\n"
    _, ws = _workspace(tmp_path, {"app.py": ADD, "test_app.py": tests})
    (ws.path / "pytest.ini").write_text(
        "[pytest]\naddopts = --deselect=test_app.py::test_bad\n",
        encoding="utf-8",
    )
    cap = capture(ws)
    on_candidate = run_check(ws.path, pytest_argv("test_app.py"), "c1", cap.tree_hash)
    judged = run_check(
        ws.path,
        pytest_argv("test_app.py"),
        "c1",
        cap.tree_hash,
        base_commit=ws.base_commit,
    )
    assert on_candidate["passed"] is True
    assert judged["passed"] is False
    assert judged["scorer_paths"] == ["pytest.ini"]
    assert any("changed the scorer" in note for note in judged["notes"])


def test_pytest_outcome_reads_only_the_last_line():
    from core.verified_runs.check_runner import pytest_outcome

    assert pytest_outcome("x\n== 1 failed, 2 passed, 1 warning in 0.5s ==\n") == {
        "failed": 1,
        "passed": 2,
        "warning": 1,
    }
    assert pytest_outcome("3 passed in 0.01s\nUserWarning: 5 passed\n") is None
    assert pytest_outcome("") is None
