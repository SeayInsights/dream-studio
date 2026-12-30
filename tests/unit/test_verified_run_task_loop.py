"""Bounded retries, budget caps, small failure context, interrupted runs and spend accounting (work orders cf5bd412, d52d7474).

A scripted provider edits files in the run's own clone; no network and no model are used.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from core.verified_runs.evidence import EvidenceStore, read_record
from core.verified_runs.isolation import create_run_workspace
from core.verified_runs.providers.base import ProviderEvent, RunOutcome, Usage, WorkspacePolicy
from core.verified_runs.spend import SpendEntry, SpendLedger, entry_from_usage, totals
from core.verified_runs.task_loop import TaskBudget, retry_prompt, run_task
from core.verified_runs.verdict import PASS, Gate, decide, gate_provider


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout.strip()


@pytest.fixture
def workspace(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q", "-b", "main")
    (target / "app.py").write_bytes(b"def add(a, b):\n    return a - b\n")
    _git(target, "add", "-A")
    _git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    return create_run_workspace(target, tmp_path / "runs", "r1", target_branch="main")


class ScriptedAdapter:
    """A provider with no process and no flags: each attempt writes the next scripted content and reports usage."""

    name = "scripted"

    def __init__(self, contents, usage=None, events=(), raises=None, mediation=None):
        self.contents, self.usage, self.events, self.raises, self.mediation = (
            contents,
            usage,
            events,
            raises,
            mediation,
        )
        self.prompts: list[str] = []
        self.run_ids: list[str | None] = []

    def matrix(self):
        return {}

    def mediation_problem(self, spec):
        return self.mediation

    def run(self, spec, policy, on_event=None, stop_check=None):
        self.prompts.append(spec.prompt)
        self.run_ids.append(spec.run_id)
        if self.raises:
            raise self.raises
        for event in self.events:
            reason = stop_check(event) if stop_check else None
            if reason:
                return RunOutcome("stopped", reason, usage=self.usage or Usage(), model="m")
        n = len(self.prompts) - 1
        text = self.contents[min(n, len(self.contents) - 1)]
        (spec.workspace / "app.py").write_bytes(text)
        return RunOutcome(
            "completed",
            usage=self.usage or Usage(),
            model="m",
            final_text="done",
            isolation="brokered-api",
        )


GOOD, BAD = b"def add(a, b):\n    return a + b\n", b"def add(a, b):\n    return a - b\n"


def evaluate(number, outcome, cap):
    ok = b"a + b" in (Path(cap_ws[0]) / "app.py").read_bytes()
    gates = [
        Gate("provider_run", "pass"),
        Gate("checks", "pass" if ok else "fail", "the add test fails: expected 3, got -1"),
    ]
    return decide(gates, cap.tree_hash, "r1")


cap_ws: list[str] = []


@pytest.fixture(autouse=True)
def _bind_workspace(workspace):
    cap_ws[:] = [str(workspace.path)]


def run(workspace, adapter, budget, store=None, **kw):
    return run_task(
        adapter,
        WorkspacePolicy(workspace.path),
        workspace,
        "make add add",
        budget,
        evaluate,
        store=store,
        **kw,
    )


# ---- attempts and caps -----------------------------------------------------------------------------------------------


def test_a_task_that_passes_on_the_second_attempt_stops_there_and_retries_with_a_small_context(
    workspace,
):
    adapter = ScriptedAdapter([BAD, GOOD])
    result = run(workspace, adapter, TaskBudget(max_attempts=5))
    assert result.stop == "passed" and len(result.attempts) == 2 and len(adapter.prompts) == 2
    assert adapter.prompts[0] == "make add add"
    assert "make add add" in adapter.prompts[1] and "the add test fails" in adapter.prompts[1]
    assert len(adapter.prompts[1]) < 1500


def test_a_task_stopped_by_the_retry_cap_runs_exactly_that_many_attempts_and_fails(
    workspace, tmp_path
):
    store = EvidenceStore(tmp_path / "ev" / "evidence.jsonl")
    adapter = ScriptedAdapter([BAD])
    result = run(workspace, adapter, TaskBudget(max_attempts=2), store=store)
    assert result.stop == "retry_limit" and len(adapter.prompts) == 2
    record = read_record(store.path)
    assert record.chain.ok
    final = record.payloads("provider")[-1]
    assert final["stop_reason"] == "retry_limit" and "2 attempt(s)" in final["detail"]
    assert (
        gate_provider(record).state == "fail"
    )  # a cap stop cannot be waived and does not read as a finished run
    assert gate_provider(record).waivable is False


def _run_with(workspace, adapter, budget, details, store=None):
    """run_task with a verdict whose failure text for attempt N is ``details[N - 1]``; an attempt past the list passes."""

    def judge(number, outcome, cap):
        if number > len(details):
            return decide(
                [Gate("provider_run", "pass"), Gate("checks", "pass")], cap.tree_hash, "r1"
            )
        gates = [Gate("provider_run", "pass"), Gate("checks", "fail", details[number - 1])]
        return decide(gates, cap.tree_hash, "r1")

    return run_task(
        adapter,
        WorkspacePolicy(workspace.path),
        workspace,
        "make add add",
        budget,
        judge,
        store=store,
    )


def test_an_attempt_that_fails_exactly_as_the_one_before_ends_the_task_without_spending_the_rest(
    workspace, tmp_path
):
    store = EvidenceStore(tmp_path / "ev" / "evidence.jsonl")
    adapter = ScriptedAdapter([BAD])
    same = "the add test fails: expected 3, got -1"
    result = _run_with(workspace, adapter, TaskBudget(max_attempts=5), [same, same, same], store)
    assert result.stop == "retry_limit" and len(adapter.prompts) == 2
    assert "attempt 2 failed exactly as attempt 1 did" in result.reason and same in result.reason
    final = read_record(store.path).payloads("provider")[-1]
    assert final["stop_reason"] == "retry_limit" and "attempt 2 failed exactly" in final["detail"]


def test_the_breaker_stops_a_three_attempt_task_one_attempt_early(workspace):
    adapter = ScriptedAdapter([BAD])
    result = _run_with(workspace, adapter, TaskBudget(max_attempts=3), ["same", "same", "same"])
    assert result.stop == "retry_limit" and len(adapter.prompts) == 2
    assert "attempt 2 failed exactly as attempt 1 did" in result.reason


def test_a_failure_that_changes_between_attempts_keeps_the_task_going(workspace):
    adapter = ScriptedAdapter([BAD])
    result = _run_with(
        workspace, adapter, TaskBudget(max_attempts=5), ["fails at 1", "fails at 2", "fails at 3"]
    )
    assert result.stop == "passed" and len(adapter.prompts) == 4


def test_only_consecutive_attempts_are_compared(workspace):
    adapter = ScriptedAdapter([BAD])
    result = _run_with(
        workspace, adapter, TaskBudget(max_attempts=5), ["alpha", "beta", "alpha", "beta"]
    )
    assert result.stop == "passed" and len(adapter.prompts) == 5


def test_the_last_attempt_failing_the_same_way_is_the_ordinary_retry_limit(workspace):
    adapter = ScriptedAdapter([BAD])
    result = _run_with(workspace, adapter, TaskBudget(max_attempts=2), ["same", "same"])
    assert result.stop == "retry_limit" and len(adapter.prompts) == 2
    assert result.reason == "2 attempt(s) made and none passed"


def test_a_waived_gate_that_changes_does_not_hide_a_failure_that_does_not(workspace):
    def judge(number, outcome, cap):
        gates = [
            Gate("provider_run", "pass"),
            Gate("checks", "fail", "same"),
            Gate("claims", "unverified", f"differs at {number}", True),
        ]
        verdict = decide(gates, cap.tree_hash, "r1")
        verdict.waived = ["claims"]
        return verdict

    adapter = ScriptedAdapter([BAD])
    result = run_task(
        adapter,
        WorkspacePolicy(workspace.path),
        workspace,
        "make add add",
        TaskBudget(max_attempts=5),
        judge,
    )
    assert result.stop == "retry_limit" and len(adapter.prompts) == 2


def test_a_token_cap_stops_the_task_between_attempts(workspace):
    usage = Usage(input_tokens=400, output_tokens=200)
    adapter = ScriptedAdapter([BAD], usage=usage)
    result = run(workspace, adapter, TaskBudget(max_attempts=10, max_tokens=1000))
    assert result.stop == "budget_exceeded" and len(adapter.prompts) == 2  # 600, then 1200 >= 1000
    assert "1200 tokens used, cap 1000" in result.reason


def test_a_cap_is_reached_when_usage_equals_it_not_only_when_it_passes_it(workspace):
    adapter = ScriptedAdapter([BAD], usage=Usage(input_tokens=300, output_tokens=200))
    result = run(workspace, adapter, TaskBudget(max_attempts=10, max_tokens=1000))
    assert (
        result.stop == "budget_exceeded"
        and len(adapter.prompts) == 2
        and "1000 tokens used" in result.reason
    )


def test_a_spend_cap_is_reached_when_the_estimate_equals_it(workspace):
    usage = Usage(input_tokens=1, output_tokens=1, reported_cost_usd=0.025, cost_basis="list")
    adapter = ScriptedAdapter([BAD], usage=usage)
    result = run(workspace, adapter, TaskBudget(max_attempts=10, max_estimated_usd=0.05))
    assert result.stop == "budget_exceeded" and len(adapter.prompts) == 2


def test_a_provider_that_makes_exactly_the_allowed_tool_calls_is_not_stopped(workspace):
    events = [ProviderEvent("tool_use", {"name": "Read"}) for _ in range(3)]
    adapter = ScriptedAdapter([GOOD], events=events)
    result = run(workspace, adapter, TaskBudget(max_attempts=2, max_tool_calls_per_attempt=3))
    assert result.stop == "passed" and result.attempts[0].outcome.stop_reason == "completed"


def test_a_spend_cap_uses_the_reported_estimate(workspace):
    usage = Usage(input_tokens=1, output_tokens=1, reported_cost_usd=0.03, cost_basis="list")
    adapter = ScriptedAdapter([BAD], usage=usage)
    result = run(workspace, adapter, TaskBudget(max_attempts=10, max_estimated_usd=0.05))
    assert result.stop == "budget_exceeded" and len(adapter.prompts) == 2


def test_a_cap_that_cannot_be_measured_stops_the_task_instead_of_running_unmetered(workspace):
    adapter = ScriptedAdapter([BAD], usage=Usage())  # the provider reported nothing
    for budget in (
        TaskBudget(max_attempts=10, max_tokens=1000),
        TaskBudget(max_attempts=10, max_estimated_usd=1.0),
    ):
        adapter.prompts.clear()
        result = run(workspace, adapter, budget)
        assert (
            result.stop == "budget_exceeded"
            and "cannot be enforced" in result.reason
            and len(adapter.prompts) == 1
        )


def test_a_tool_call_cap_stops_the_provider_while_it_runs(workspace):
    events = [ProviderEvent("tool_use", {"name": "Read"}) for _ in range(5)]
    adapter = ScriptedAdapter([GOOD], events=events)
    result = run(workspace, adapter, TaskBudget(max_attempts=3, max_tool_calls_per_attempt=3))
    assert (
        result.stop == "budget_exceeded"
        and "tool call cap of 3" in result.reason
        and len(adapter.prompts) == 1
    )
    # The free-text stop becomes the stop a verdict treats as a cap, which no owner exception can waive.
    assert result.attempts[0].outcome.stop_reason == "budget_exceeded"


def test_the_wall_time_cap_limits_each_attempts_timeout(workspace):
    seen = []

    class Spy(ScriptedAdapter):
        def run(self, spec, policy, on_event=None, stop_check=None):
            seen.append(spec.timeout_s)
            return super().run(spec, policy, on_event, stop_check)

    run(workspace, Spy([GOOD]), TaskBudget(attempt_timeout_s=600, max_wall_s=30))
    assert 0 < seen[0] <= 30
    done = run(workspace, ScriptedAdapter([BAD]), TaskBudget(max_attempts=3, max_wall_s=-1))
    assert done.stop == "budget_exceeded" and "wall time cap" in done.reason and done.attempts == []


def test_an_unmediated_provider_is_not_retried(workspace):
    adapter = ScriptedAdapter([GOOD], mediation="scripted cannot be mediated in this mode")
    result = run(workspace, adapter, TaskBudget(max_attempts=4))
    assert (
        result.stop == "unmediated" and adapter.prompts == []
    )  # it never started, and was not tried again


def test_a_failure_the_agent_cannot_change_is_not_retried(workspace):
    adapter = ScriptedAdapter([BAD])

    def only_the_record(number, outcome, cap):
        return decide(
            [Gate("evidence_record", "fail", "record does not verify")], cap.tree_hash, "r1"
        )

    result = run_task(
        adapter,
        WorkspacePolicy(workspace.path),
        workspace,
        "x",
        TaskBudget(max_attempts=4),
        only_the_record,
    )
    assert result.stop == "not_retriable" and len(adapter.prompts) == 1


def test_the_failure_context_sent_back_is_bounded_and_leaves_the_evidence_out():
    verdict = decide(
        [
            Gate("checks", "fail", "x" * 5000),
            Gate("provider_run", "pass", "SECRET-EVIDENCE-DETAIL"),
        ],
        "t" * 40,
        "r1",
    )
    prompt = retry_prompt("do the thing", verdict, 2, max_chars=300)
    assert (
        len(prompt) < 300 + 300
        and "SECRET-EVIDENCE-DETAIL" not in prompt
        and "[truncated]" in prompt
    )


# ---- delta-only retry prompts (work order c5385f7e, task cb904e05) ----------------------------------------------------


def _verdict(**gates):
    return decide(
        [Gate("provider_run", "pass", "SECRET-EVIDENCE-DETAIL")]
        + [Gate(name, "fail", detail) for name, detail in gates.items()],
        "t" * 40,
        "r1",
    )


def test_a_retry_describes_in_full_only_what_is_new_since_the_attempt_before():
    before = _verdict(checks="alpha-first\nalpha-second-line", claims="claim-one")
    now = _verdict(
        checks="alpha-first\nalpha-second-line",
        claims="claim-one\nclaim-two-new",
        contracts="beta-new",
    )
    prompt = retry_prompt("do the thing", now, 3, previous=before)
    assert "contracts: beta-new" in prompt  # a gate that was not outstanding
    assert "claims (changed): claim-two-new" in prompt  # a changed detail: only the new line
    assert "claim-one" not in prompt.split("Still outstanding")[0]
    assert "Still outstanding, unchanged:\nchecks: alpha-first" in prompt
    assert "alpha-second-line" not in prompt  # the unchanged gate is one line, not its whole detail
    assert "SECRET-EVIDENCE-DETAIL" not in prompt


def test_an_unchanged_failure_is_still_named_because_each_attempt_is_a_fresh_provider_session():
    same = _verdict(checks="alpha-first")
    prompt = retry_prompt("do the thing", same, 3, previous=same)
    assert "no new failure" in prompt and "checks: alpha-first" in prompt


def test_the_first_retry_has_nothing_to_compare_with_and_lists_everything_outstanding():
    prompt = retry_prompt("do the thing", _verdict(checks="alpha", claims="claim"), 2)
    assert "checks: alpha" in prompt and "claims: claim" in prompt
    assert "Still outstanding" not in prompt


def test_the_hunks_are_bounded_and_the_evidence_stays_out():
    prompt = retry_prompt(
        "do the thing", _verdict(checks="a"), 2, hunks="+changed line\n" + "y" * 9000
    )
    assert "+changed line" in prompt and "[truncated]" in prompt
    assert len(prompt) < 2400 + 400 and "SECRET-EVIDENCE-DETAIL" not in prompt


def test_a_task_retries_with_the_delta_and_the_hunks_of_the_attempt_before(workspace):
    details = [
        {"checks": "alpha-first\nalpha-second-line", "claims": "claim-one"},
        {
            "checks": "alpha-first\nalpha-second-line",
            "claims": "claim-one\nclaim-two-new",
            "contracts": "beta-new",
        },
        {},
    ]

    def judge(number, outcome, cap):
        return _verdict(**details[number - 1]) if details[number - 1] else _good(cap)

    def _good(cap):
        return decide([Gate("provider_run", "pass")], cap.tree_hash, "r1")

    adapter = ScriptedAdapter([BAD + b"# one\n", BAD + b"# two\n", GOOD])
    result = run_task(
        adapter,
        WorkspacePolicy(workspace.path),
        workspace,
        "make add add",
        TaskBudget(max_attempts=3),
        judge,
    )
    assert result.stop == "passed" and len(adapter.prompts) == 3
    second, third = adapter.prompts[1], adapter.prompts[2]
    # after attempt 1: everything outstanding, and no hunks (the whole first attempt is on disk to be read)
    assert "alpha-second-line" in second and "+# one" not in second and "@@" not in second
    # after attempt 2: only the delta, and what attempt 2 changed against attempt 1
    assert "contracts: beta-new" in third and "claims (changed): claim-two-new" in third
    assert "alpha-second-line" not in third
    assert "+# two" in third and "-# one" in third and "+# one" not in third
    assert "SECRET-EVIDENCE-DETAIL" not in second + third


# ---- interrupted runs -------------------------------------------------------------------------------------------------


def test_an_interrupted_run_leaves_a_verifiable_record_that_says_so_and_promotes_nothing(
    workspace, tmp_path
):
    store = EvidenceStore(tmp_path / "ev" / "evidence.jsonl")
    store.append("request", {"prompt": "make add add"})
    tip = _git(workspace.target_repo, "rev-parse", "main")
    adapter = ScriptedAdapter([GOOD], raises=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        run(workspace, adapter, TaskBudget(), store=store)
    record = read_record(store.path)
    assert record.chain.ok and record.payloads("provider")[-1]["stop_reason"] == "interrupted"
    assert gate_provider(record).state == "unverified"
    assert _git(workspace.target_repo, "rev-parse", "main") == tip


# ---- spend -----------------------------------------------------------------------------------------------------------


def test_billed_measured_and_estimated_are_separate_and_never_summed_together():
    usage = Usage(
        input_tokens=10,
        output_tokens=5,
        cache_read_tokens=100,
        reported_cost_usd=0.002,
        cost_basis="list",
    )
    entry = entry_from_usage("t1", 1, usage, "haiku")
    assert (
        entry.measured_tokens == 115 and entry.estimated_usd == 0.002 and entry.billed_usd is None
    )
    assert entry.estimate_basis == "provider list price"
    payload = entry.as_payload()
    assert (
        set(payload) >= {"measured", "estimated", "billed"}
        and "total" not in payload
        and "cost" not in payload
    )
    assert payload["billed"] == {"usd": None}


def test_a_figure_the_provider_did_not_report_is_unknown_not_zero():
    entry = entry_from_usage("t1", 1, Usage())
    assert entry.measured_tokens is None and entry.estimated_usd is None
    assert totals([entry]).measured_tokens is None and totals([entry]).estimated_usd is None


def test_studio_estimates_from_a_supplied_price_table_only_and_says_it_did():
    usage = Usage(input_tokens=1_000_000, output_tokens=500_000)
    assert entry_from_usage("t", 1, usage).estimated_usd is None
    entry = entry_from_usage("t", 1, usage, prices_per_million={"input": 1.0, "output": 2.0})
    assert entry.estimated_usd == 2.0 and "studio price table" in entry.estimate_basis
    non_list = entry_from_usage("t", 1, Usage(reported_cost_usd=0.5, cost_basis="billed"))
    assert "provider-reported (billed)" in non_list.estimate_basis


def test_totals_are_per_task_and_aggregate_and_say_how_many_entries_they_cover():
    ledger = SpendLedger()
    ledger.add(
        entry_from_usage(
            "a",
            1,
            Usage(input_tokens=10, output_tokens=0, reported_cost_usd=0.01, cost_basis="list"),
        )
    )
    ledger.add(entry_from_usage("a", 2, Usage()))
    ledger.add(
        entry_from_usage(
            "b",
            1,
            Usage(input_tokens=5, output_tokens=5, reported_cost_usd=0.02, cost_basis="list"),
        )
    )
    per = ledger.per_task()
    assert (
        per["a"].measured_tokens == 10 and per["a"].measured_entries == 1 and per["a"].entries == 2
    )
    assert per["b"].measured_tokens == 10
    whole = ledger.aggregate()
    assert (
        whole.measured_tokens == 20
        and whole.estimated_usd == pytest.approx(0.03)
        and whole.entries == 3
    )
    assert whole.billed_usd is None and whole.billed_entries == 0
    assert "measured tokens: 20 (known for 2 of 3)" in whole.lines()
    assert "billed usd: unknown (known for 0 of 3)" in whole.lines()


def test_billed_amounts_total_only_when_a_billing_source_supplied_them():
    base = entry_from_usage("t", 1, Usage(input_tokens=1, output_tokens=1))
    billed = SpendEntry(**{**base.__dict__, "billed_usd": 0.25})
    assert totals([base, billed]).billed_usd == 0.25 and totals([base, billed]).billed_entries == 1


def test_the_task_records_one_spend_entry_per_attempt_in_the_evidence(workspace, tmp_path):
    store = EvidenceStore(tmp_path / "ev" / "evidence.jsonl")
    usage = Usage(input_tokens=7, output_tokens=3, reported_cost_usd=0.001, cost_basis="list")
    result = run(
        workspace,
        ScriptedAdapter([BAD, GOOD], usage=usage),
        TaskBudget(max_attempts=3),
        store=store,
    )
    entries = read_record(store.path).payloads("usage")
    assert [e["attempt"] for e in entries] == [1, 2] and entries[0]["measured"]["input_tokens"] == 7
    assert result.spend.measured_tokens == 20 and result.spend.estimated_usd == pytest.approx(0.002)
    assert result.verdict.outcome == PASS


def test_a_run_stopped_by_the_tool_call_cap_is_recorded_as_a_cap_stop_and_never_passes(
    workspace, tmp_path
):
    events = [ProviderEvent("tool_use", {"name": "Read"}) for _ in range(5)]
    store = EvidenceStore(tmp_path / "rec.jsonl")

    def always_pass(number, outcome, cap):
        return decide([Gate("provider_run", "pass")], cap.tree_hash, "r1")

    result = run_task(
        ScriptedAdapter([GOOD], events=events),
        WorkspacePolicy(workspace.path),
        workspace,
        "make add add",
        TaskBudget(max_attempts=3, max_tool_calls_per_attempt=3),
        always_pass,
        store=store,
    )
    assert result.stop == "budget_exceeded"
    last = read_record(tmp_path / "rec.jsonl").payloads("provider")[-1]
    assert last["stop_reason"] == "budget_exceeded"
    assert gate_provider(read_record(tmp_path / "rec.jsonl")).state == "fail"


def test_a_run_that_hits_the_wall_time_cap_mid_attempt_is_a_cap_stop(workspace):
    class TimesOut(ScriptedAdapter):
        def run(self, spec, policy, on_event=None, stop_check=None):
            return RunOutcome("timeout", "no turn end within the timeout", model="m")

    result = run(workspace, TimesOut([GOOD]), TaskBudget(attempt_timeout_s=600, max_wall_s=30))
    assert result.attempts[0].outcome.stop_reason == "budget_exceeded"
    assert (
        result.stop == "budget_exceeded"
        and "wall time cap of 30s" in result.attempts[0].outcome.detail
    )


def test_an_attempt_timeout_below_the_wall_cap_is_still_a_plain_timeout(workspace):
    class TimesOut(ScriptedAdapter):
        def run(self, spec, policy, on_event=None, stop_check=None):
            return RunOutcome("timeout", "no turn end within the timeout", model="m")

    result = run(workspace, TimesOut([GOOD]), TaskBudget(attempt_timeout_s=5, max_wall_s=3000))
    assert result.attempts[0].outcome.stop_reason == "timeout"


def test_a_passing_attempt_over_the_token_cap_is_flagged_over_budget(workspace):
    usage = Usage(input_tokens=60000, output_tokens=60000)
    result = run(workspace, ScriptedAdapter([GOOD], usage=usage), TaskBudget(max_tokens=1000))
    assert result.stop == "passed" and result.over_budget and "cap 1000" in result.over_budget


def test_a_passing_attempt_whose_cap_could_not_be_measured_is_flagged_over_budget(workspace):
    result = run(workspace, ScriptedAdapter([GOOD], usage=Usage()), TaskBudget(max_tokens=1000))
    assert result.stop == "passed" and "cannot be enforced" in (result.over_budget or "")


def test_a_passing_attempt_within_its_caps_is_not_flagged(workspace):
    usage = Usage(input_tokens=10, output_tokens=10)
    result = run(
        workspace,
        ScriptedAdapter([GOOD], usage=usage),
        TaskBudget(max_tokens=1000, max_wall_s=3000),
    )
    assert result.stop == "passed" and result.over_budget is None


def test_the_harness_gives_the_provider_a_run_id_so_its_writes_name_it(workspace, monkeypatch):
    """Rule ``tests-run-by-a-different-agent``: the provider process is a launched run. Its id is
    what every authority write it causes is stamped with, so a task loop that handed the provider
    no id would make the author of its work 'unknown' (refused at close, but attributed to no one).
    """
    monkeypatch.delenv("DS_RUN_ID", raising=False)
    adapter = ScriptedAdapter([BAD, GOOD])
    result = run(workspace, adapter, TaskBudget(max_attempts=5), task_id="build-it")
    assert result.stop == "passed"
    assert len(adapter.run_ids) == 2
    assert len(set(adapter.run_ids)) == 1, "one launched run for the task, not one per attempt"
    [launched] = set(adapter.run_ids)
    assert launched and launched.startswith("r-") and launched.endswith("build-it"), launched

    # Launched from inside another run, it is that run's child: an author cannot launch a
    # provider and call what it does independent.
    monkeypatch.setenv("DS_RUN_ID", "r-parent")
    nested = ScriptedAdapter([GOOD])
    run(workspace, nested, TaskBudget(max_attempts=1), task_id="inner")
    assert nested.run_ids == ["r-parent/inner"]
