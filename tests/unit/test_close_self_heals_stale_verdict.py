"""A stale review verdict is re-verified by the system, not escalated to the operator.

Escalation altitude: interrupt a human for DECISIONS, never for bookkeeping the system can
redo itself. Staleness means commits landed after the verdict was produced -- the normal
state of a work order whose own fixes are still landing.

The line these tests hold is that self-healing must never soften a verdict. A stale
artifact gets refreshed; a review that genuinely fails still blocks the close. Every test
drives `close_main.refresh_stale_review`, the function close_work_order calls, so deleting
or weakening it turns them red.
"""

from __future__ import annotations

from core.work_orders.close_main import refresh_stale_review

STALE = "independent_review: verdict is stale - 2 commits landed after"


def _run(ok, reason, answers, *, force=False, verify_raises=False):
    calls = {"verify": 0, "gate": 0}
    queue = list(answers)

    def gate():
        calls["gate"] += 1
        return queue.pop(0)

    def verify():
        calls["verify"] += 1
        if verify_raises:
            raise RuntimeError("provider unavailable")

    meta: dict = {}
    result = refresh_stale_review(ok, reason, force=force, run_gate=gate, verify=verify, meta=meta)
    return result, calls, meta


def test_a_stale_verdict_triggers_one_re_verify_and_a_fresh_gate_check() -> None:
    result, calls, meta = _run(False, STALE, [(True, "")])
    assert result == (True, "")
    assert calls == {"verify": 1, "gate": 1}, "refresh once, then re-evaluate the gate"
    assert meta["independent_review_refreshed"] is True


def test_a_failing_review_is_not_healed_into_a_pass() -> None:
    """The line that must not move: a refresh that still fails keeps the REAL failure."""
    failing = (False, "independent_review: verdict did not pass (composite 0.41)")
    result, calls, _ = _run(False, STALE, [failing])
    assert result == failing
    assert calls["verify"] == 1


def test_only_staleness_triggers_the_re_verify() -> None:
    """A missing or unenveloped verdict means no certified review exists. Re-verifying it
    would manufacture the certification the operator is meant to obtain deliberately."""
    for reason in (
        "independent_review: no verdict recorded",
        "independent_review: verdict is not enveloped",
        "",
        None,
    ):
        result, calls, meta = _run(False, reason, [])
        assert result == (False, reason)
        assert calls == {"verify": 0, "gate": 0}, reason
        assert not meta


def test_a_passing_gate_and_a_forced_close_are_left_alone() -> None:
    assert _run(True, "", [])[1] == {"verify": 0, "gate": 0}
    _, calls, _ = _run(False, STALE, [], force=True)
    assert calls == {"verify": 0, "gate": 0}, "a forced close must not spend minutes re-verifying"


def test_a_failed_re_verify_does_not_mask_the_gate() -> None:
    """If the refresh itself errors, the original gate failure is still what is reported.

    Swallowing the error and continuing would turn a provider outage into a silent pass --
    the compared-nothing-reported-clean shape, at the certification boundary.
    """
    result, calls, meta = _run(False, STALE, [], verify_raises=True)
    assert result == (False, STALE)
    assert calls["gate"] == 0, "no fresh answer exists to trust after a failed refresh"
    assert "RuntimeError" in meta["independent_review_refresh_error"]
    assert "independent_review_refreshed" not in meta
