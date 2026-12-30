"""A grader miss is retried up to 20 times, and a timeout keeps its full budget.

Operator rule: run up to 20 attempts looking for one clean verdict.

Measured over one session: FOUR grader timeouts to one success, every one at the 360s
collect budget, each leaving a work order uncloseable behind an
``independent_review: unreviewable`` gate. Two things were wrong.

* There was exactly ONE retry. On a flaky provider that is a coin flip, not a policy.
* The retry was given a SHORTER budget than the call that just timed out -- 60s against
  the 360s that had already expired. A timeout means the call needed MORE time, so the
  single retry it got was near-certain to expire too. That inversion is why four
  consecutive timeouts never recovered.

These drive the real ``collect_grader_with_retry`` with a stubbed spawn/collect, so the
attempt count and the budget chosen per miss are observed rather than assumed.
"""

from __future__ import annotations

import pytest

from core.work_orders import verify_graders


@pytest.fixture
def stub(monkeypatch):
    """Replace spawn/collect so each attempt's outcome and budget are controllable."""
    calls: list[int] = []

    monkeypatch.setattr(verify_graders, "_spawn_grader", lambda *a, **k: object())

    def install(outcomes):
        seq = list(outcomes)

        def _collect(_proc, timeout=None):
            calls.append(timeout)
            outcome = seq.pop(0) if seq else {"verdict": "clean"}
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(verify_graders, "_collect_grader", _collect)
        return calls

    return install


def test_a_transient_miss_is_retried_until_a_clean_verdict(stub) -> None:
    """Three misses then a clean answer: the clean answer is what comes back."""
    calls = stub(
        [
            {"unreviewable": True, "reason": "grader_no_summary"},
            {"unreviewable": True, "reason": "grader_no_summary"},
            {"_grader_error": "not json"},
            {"verdict": "clean", "completion_score": 1.0},
        ]
    )
    result = verify_graders.collect_grader_with_retry("prompt", None, role="completion")

    assert result.get("verdict") == "clean", result
    assert result.get("grader_attempts") == 4, "the attempt count must be reported"
    assert len(calls) == 4


def test_a_timeout_keeps_the_full_collect_budget(stub) -> None:
    """The inversion that made four consecutive timeouts unrecoverable.

    The retry budget exists for a formatting flake, where a short second look suffices.
    Applying it to a timeout hands the call LESS time than the one that just expired.
    """
    timeout_exc = Exception("Command '['claude', '--print']' timed out after 360 seconds")
    calls = stub([timeout_exc, {"verdict": "clean"}])
    verify_graders.collect_grader_with_retry("prompt", None, role="completion")

    full = verify_graders.role_collect_timeout("completion")
    assert calls[1] == full, (
        f"a timeout retry was given {calls[1]}s after {full}s expired; a call that ran out "
        "of time must not be handed less time"
    )


def test_a_formatting_flake_uses_the_shorter_retry_budget(stub) -> None:
    """The counterpart: without it, every miss would take the long window."""
    calls = stub([{"_grader_error": "replied in prose"}, {"verdict": "clean"}])
    verify_graders.collect_grader_with_retry("prompt", None, role="completion")

    assert calls[1] == verify_graders.role_retry_timeout("completion")


def test_attempts_are_capped(stub, monkeypatch) -> None:
    """A provider that never answers is tried exactly 20 times, counted by what it did.

    The rule says 20, so the expectation is the literal 20 and the evidence is behaviour: the
    number of processes spawned and collected. Comparing with ``_MAX_GRADER_ATTEMPTS`` would
    follow the constant wherever it was edited, so raising the cap to 40 would still pass.
    """
    spawned: list[int] = []
    monkeypatch.setattr(
        verify_graders, "_spawn_grader", lambda *a, **k: spawned.append(1) or object()
    )
    calls = stub([{"unreviewable": True, "reason": "grader_no_summary"}] * 40)
    result = verify_graders.collect_grader_with_retry("prompt", None, role="completion")

    assert len(spawned) == 20, f"the grader was spawned {len(spawned)} times, not 20"
    assert len(calls) == 20
    assert result.get("unreviewable") is True, "an exhausted retry stays unreviewable"
    assert result.get("grader_attempts") == 20


def test_operator_can_cap_this_run_at_one_attempt(stub, monkeypatch) -> None:
    monkeypatch.setenv("DS_GRADER_MAX_ATTEMPTS", "1")
    calls = stub([{"unreviewable": True, "reason": "grader_no_summary"}] * 3)
    result = verify_graders.collect_grader_with_retry("prompt", None, role="completion")
    assert len(calls) == 1
    assert result["grader_attempts"] == 1
    assert "attempt ceiling" in result["grader_retry_stopped_by"]


def test_invalid_operator_attempt_cap_fails_closed(stub, monkeypatch) -> None:
    monkeypatch.setenv("DS_GRADER_MAX_ATTEMPTS", "0")
    monkeypatch.delenv(verify_graders._MOCK_ENV, raising=False)
    calls = stub([{"unreviewable": True, "reason": "grader_no_summary"}])
    with pytest.raises(ValueError, match="DS_GRADER_MAX_ATTEMPTS"):
        verify_graders.collect_grader_with_retry("prompt", None, role="completion")
    assert calls == []
    with pytest.raises(ValueError, match="DS_GRADER_MAX_ATTEMPTS"):
        verify_graders._run_graders_parallel({"completion": "prompt"})
    assert calls == []


def test_a_missing_cli_is_not_retried(stub) -> None:
    """A re-spawn cannot conjure a missing binary; retrying 20 times would waste minutes."""
    calls = stub([{"unreviewable": True, "reason": "grader_cli_unavailable"}])
    verify_graders.collect_grader_with_retry("prompt", None, role="completion")

    assert len(calls) == 1, "a structurally-absent provider must fail fast"


def test_a_clean_first_answer_is_not_retried(stub) -> None:
    """Guards against a loop that retries regardless, burning 20 provider calls per grade."""
    calls = stub([{"verdict": "clean"}])
    result = verify_graders.collect_grader_with_retry("prompt", None, role="completion")

    assert len(calls) == 1
    assert "grader_attempts" not in result, "a first-time success reports no attempt count"


def test_the_parallel_path_shares_the_policy() -> None:
    """The live `ds work-order verify` takes the parallel path, not the serial one.

    Fixing only ``collect_grader_with_retry`` would have left every real verify on a
    single retry -- fixed-in-one-branch-not-its-sibling, the shape found four times this
    session. Asserted on the source because the parallel path spawns a real process pool.
    """
    from pathlib import Path

    source = Path(verify_graders.__file__).read_text(encoding="utf-8")
    serial_start = source.index("def collect_grader_with_retry")
    parallel_start = source.index("def _run_graders_parallel")
    serial = source[serial_start:parallel_start]
    parallel = source[parallel_start:]

    # Both ceilings now live in ONE helper that both paths call, which is stronger than
    # each path spelling the cap itself: a change to the policy cannot reach one path and
    # miss the other. This test previously asserted the literal _MAX_GRADER_ATTEMPTS
    # appeared inside each loop -- true of the old copy-paste shape, and stale the moment
    # the policy was shared.
    for name, chunk in (("serial", serial), ("parallel", parallel)):
        assert "_retry_budget_exhausted(started, attempts)" in chunk, (
            f"the {name} path does not consult the shared retry budget, so the attempt and"
            " time ceilings can drift apart between the two paths"
        )
    assert (
        "role_collect_timeout(name) if timed_out" in parallel
    ), "the parallel path must also keep the full budget after a timeout"
    assert (
        "role_collect_timeout(role) if timed_out" in serial
    ), "the serial path must also keep the full budget after a timeout"


# --------------------------------------------------------------------------------------
# The WALL-CLOCK ceiling. The attempt count alone is not a budget: 20 attempts x a 360s
# collect window is two hours on ONE role, and a work order runs several. Measured on the
# close sweep of 2026-09-07, one verify sat past 20 minutes on a role that kept timing out.
# --------------------------------------------------------------------------------------


def test_a_time_ceiling_exists_alongside_the_attempt_ceiling():
    assert verify_graders._MAX_GRADER_ATTEMPTS == 20, "the operator's rule is 20 attempts"
    assert verify_graders._MAX_GRADER_RETRY_SECONDS > 0, (
        "20 attempts at the full collect budget is two hours on one role; the attempt count"
        " alone is not a budget"
    )


def test_the_attempt_ceiling_stops_the_retrying_and_says_so():
    exhausted = verify_graders._retry_budget_exhausted(
        __import__("time").monotonic(), verify_graders._MAX_GRADER_ATTEMPTS
    )
    assert exhausted is not None
    assert "attempt ceiling" in exhausted


def test_the_time_ceiling_stops_the_retrying_and_says_so():
    long_ago = __import__("time").monotonic() - (verify_graders._MAX_GRADER_RETRY_SECONDS + 1)
    exhausted = verify_graders._retry_budget_exhausted(long_ago, 2)
    assert exhausted is not None
    assert "time ceiling" in exhausted
    assert "2 attempt" in exhausted, "the reason must say how many attempts were spent"


def test_there_is_room_while_both_ceilings_are_unmet():
    assert verify_graders._retry_budget_exhausted(__import__("time").monotonic(), 1) is None


def test_giving_up_is_recorded_on_the_result_not_left_silent():
    """A stall reported as a stall is actionable; a stall reported as nothing is not."""
    calls = {"n": 0}

    def _never_succeeds(prompt, profile, *, timeout):
        calls["n"] += 1
        return None

    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(verify_graders, "_retry_grader_once", _never_succeeds)
        monkey.setattr(verify_graders, "_MAX_GRADER_ATTEMPTS", 3)

        class _Proc:
            pass

        monkey.setattr(
            verify_graders,
            "_collect_grader",
            lambda proc, timeout: {"unreviewable": True, "_grader_error": "timed out"},
        )
        monkey.setattr(verify_graders, "_spawn_grader", lambda *a, **k: _Proc())
        result = verify_graders.collect_grader_with_retry("p", None, role="completion")
    finally:
        monkey.undo()

    assert result.get("grader_attempts") == 3
    assert "attempt ceiling" in str(result.get("grader_retry_stopped_by"))
    assert calls["n"] == 2, "it must stop retrying at the ceiling, not run past it"


# --------------------------------------------------------------------------------------
# QUOTA. A re-spawn cannot conjure capacity, so an exhausted provider is not retryable --
# the same reason grader_cli_unavailable is not. Unlike a missing binary it arrives looking
# like an ordinary non-JSON reply, which is how it consumed retries unnoticed: measured
# 2026-09-07, five work orders in one close sweep came back with the raw body "You've hit
# your session limit - resets 5pm (America/New_York)".
# --------------------------------------------------------------------------------------

_REAL_QUOTA_BODY = (
    "Grader returned non-JSON.\nRaw:\nYou've hit your session limit "
    "- resets 5pm (America/New_York)"
)


def test_the_measured_quota_reply_is_not_retried():
    """Verbatim from the run that exposed this, not a paraphrase of it."""
    result = {"unreviewable": True, "_grader_error": _REAL_QUOTA_BODY}
    assert verify_graders.quota_exhausted(result)
    assert verify_graders._should_retry(result) is False


@pytest.mark.parametrize(
    "body",
    [
        "rate limit exceeded",
        "429 Too Many Requests",
        "Usage limit reached for this account",
        "monthly quota exhausted",
    ],
)
def test_other_capacity_replies_are_not_retried(body):
    assert verify_graders._should_retry({"unreviewable": True, "_grader_error": body}) is False


def test_a_genuine_formatting_flake_is_still_retried():
    """The retry policy must keep working for what it was built for.

    A quota check that swallowed ordinary non-JSON would silently disable the whole
    twenty-attempt policy -- a worse defect than the one being fixed, and invisible.
    """
    result = {"unreviewable": True, "_grader_error": "Grader returned non-JSON.\nRaw:\n{oops"}
    assert verify_graders.quota_exhausted(result) is False
    assert verify_graders._should_retry(result) is True


def test_a_timeout_is_still_retried():
    result = {"unreviewable": True, "_grader_error": "Command '['claude']' timed out after 360s"}
    assert verify_graders._should_retry(result) is True


def test_a_clean_verdict_is_never_retried():
    assert verify_graders._should_retry({"passed": True, "score": 4}) is False


def test_a_missing_cli_is_still_not_retried():
    """The pre-existing non-retryable case, pinned alongside the new one."""
    result = {"unreviewable": True, "reason": "grader_cli_unavailable", "_grader_error": "no cli"}
    assert verify_graders._should_retry(result) is False


def test_the_word_quota_in_ordinary_prose_does_not_disable_retrying():
    """`quota_exhausted` reads the provider's reply, not the work under review.

    A grader whose finding legitimately discusses a quota -- reviewing rate-limit code, say
    -- must not be classified as an exhausted provider, because that would turn a real
    verdict into a permanent no-retry.
    """
    verdict = {"passed": False, "findings": ["the quota check is missing a test"]}
    assert verify_graders.quota_exhausted(verdict) is False
    assert verify_graders._should_retry(verdict) is False  # a real verdict, nothing to retry


def test_prompt_too_long_is_not_retried(stub) -> None:
    """The same input is the same size: a size rejection is answered once, not twenty times.

    Measured 2026-12-22: three graders each drew "Prompt is too long" and each was re-sent
    20 times for a work order whose range spanned 1592 files.
    """
    calls = stub([{"_grader_error": "Grader returned non-JSON.\nRaw:\nPrompt is too long"}] * 30)
    result = verify_graders.collect_grader_with_retry("prompt", None, role="completion")
    assert len(calls) == 1
    assert verify_graders.prompt_rejected_for_size(result)
    assert not verify_graders._should_retry(result)


def test_the_phrase_context_window_in_a_findings_list_does_not_disable_retrying() -> None:
    """Only the provider's error text counts, never a verdict that discusses prompt size."""
    verdict = {"passed": False, "findings": ["the prompt is too long for the context window"]}
    assert verify_graders.prompt_rejected_for_size(verdict) is False
