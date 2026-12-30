"""One task, a bounded number of attempts, and the caps that end it (work order cf5bd412).

The loop runs the provider through ``run_mediated``, captures what it left, asks ``evaluate`` for a verdict, and retries
only while the verdict can be acted on and the caps allow. Everything it decides is recorded in the evidence store.

WHAT A CAP CAN AND CANNOT STOP.
  attempts, wall time, tool calls per attempt - enforced while the provider runs (wall time is the process timeout; tool
                      calls are counted from the event stream and the run is stopped when the cap is passed).
  tokens, estimated spend - the provider reports usage when its turn ends, so these are checked after each attempt and
                      before the next. One attempt can overshoot them. If a token or spend cap is set and the provider
                      reported nothing to measure it against, the loop stops rather than carry on unmetered.
  repeated failure - an attempt that fails with exactly what the one before it failed with ends the task early as a
                      ``retry_limit``, unless a cap above stops it first: the retry prompt is built from what is outstanding,
                      so another attempt would be asked the same thing again.
A task stopped by a cap ends with a ``provider`` evidence entry whose stop reason is ``retry_limit`` or
``budget_exceeded``; the verdict reads FAIL from it, and a cap stop cannot be waived by an owner exception.

THE AGENT GETS THE SMALLEST USEFUL FAILURE CONTEXT. A retry prompt carries the original request and what is outstanding,
bounded in length, as a DELTA against the attempt before: a gate that is new, or whose detail changed, is described in
full (a changed detail only by the lines that are new), a gate that is outstanding exactly as before is one short line,
and from the second retry on the hunks the last attempt changed follow. A provider session is a fresh process each attempt, so an unchanged
failure is still named, never dropped. The symbol context a run starts with is sent on the first attempt only. The
evidence, the raw event log and the other attempts stay in the record for the operator; they are not fed back to the
provider. The one exception is opt-in: when the owner names a local model (``local_model``), a summary of what the
failing checks printed, with their last raw lines, is added to the retry prompt; with no local model the retry prompt
carries no check output.
"""

from __future__ import annotations

import math
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from core.verified_runs.evidence import EvidenceStore
from core.verified_runs.isolation import Capture, RunWorkspace, _git_env, _hardened, capture
from core.verified_runs.providers.base import (
    Policy,
    ProviderAdapter,
    ProviderEvent,
    RunOutcome,
    RunSpec,
    run_mediated,
)
from core.verified_runs.run_id import new_run_id
from core.verified_runs.spend import SpendLedger, Totals, entry_from_usage
from core.verified_runs.verdict import PASS, PASS_BY_EXCEPTION, Gate, Verdict

# Gates whose failure the agent can act on by changing files. A run that fails only on the others (the record, the
# tree binding, an unmediated path) would fail again the same way, so it is not retried.
AGENT_FIXABLE = frozenset(
    {
        "checks",
        "claims",
        "change_analysis",
        "duplicates",
        "reference_integrity",
        "diagnostics",
        "contracts",
        "test_effectiveness",
        "ignored_files",
        "change",
    }
)


@dataclass(frozen=True)
class TaskBudget:
    max_attempts: int = 3
    max_tokens: int | None = None
    max_estimated_usd: float | None = None
    max_tool_calls_per_attempt: int | None = None
    attempt_timeout_s: float = 600.0
    max_wall_s: float | None = None

    def __post_init__(self) -> None:
        """A cap that is NaN or infinite never stops the task; a spend cap or attempt timeout of zero never lets one start.

        A wall-time cap already used up (zero or less) is a legitimate cap, and stops the task before an attempt starts.
        """
        for name in ("max_estimated_usd", "max_wall_s", "attempt_timeout_s"):
            value = getattr(self, name)
            if value is not None and not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number, not {value!r}")
        for name in ("max_estimated_usd", "attempt_timeout_s"):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f"{name} must be above zero, not {value!r}")
        for name in ("max_attempts", "max_tokens", "max_tool_calls_per_attempt"):
            value = getattr(self, name)
            if value is not None and (isinstance(value, bool) or value < 1):
                raise ValueError(f"{name} must be at least 1, not {value!r}")


@dataclass
class Attempt:
    number: int
    outcome: RunOutcome
    capture: Capture
    verdict: Verdict


@dataclass
class TaskResult:
    stop: str  # passed | retry_limit | budget_exceeded | not_retriable | unmediated | interrupted
    reason: str
    attempts: list[Attempt] = field(default_factory=list)
    spend: Totals | None = None
    # Set when an attempt passed but the task was over a cap (tokens, spend, wall time) or a cap could not be measured.
    # The verdict is still the verdict; the task is not promoted on its own, and the reason is here and in the record.
    over_budget: str | None = None

    @property
    def verdict(self) -> Verdict | None:
        return self.attempts[-1].verdict if self.attempts else None


#: Characters of the previous attempt's changed hunks a retry prompt carries.
MAX_HUNK_CHARS = 2400
#: The most characters of check output a retry prompt carries when the caller supplies some (a summary and a few raw lines).
MAX_FAILURE_OUTPUT_CHARS = 2000
#: Characters kept of an outstanding gate that has not changed since the attempt before.
_UNCHANGED_LINE_CHARS = 160


def _outstanding_gates(verdict: Verdict) -> list[Gate]:
    return [g for g in verdict.gates if g.state != "pass" and g.name not in verdict.waived]


def _delta(verdict: Verdict, previous: Verdict) -> tuple[list[str], list[str]]:
    """(new, unchanged): what is outstanding now that was not outstanding as it is, and what is outstanding as before."""
    before = {g.name: g for g in _outstanding_gates(previous)}
    new: list[str] = []
    unchanged: list[str] = []
    for gate in _outstanding_gates(verdict):
        old = before.get(gate.name)
        if old is None or old.state != gate.state:
            new.append(f"{gate.name}: {gate.detail}")
        elif old.detail == gate.detail:
            first = gate.detail.strip().splitlines()[0] if gate.detail.strip() else ""
            if len(first) > _UNCHANGED_LINE_CHARS:
                first = first[: _UNCHANGED_LINE_CHARS - 3] + "..."
            unchanged.append(f"{gate.name}: {first}" if first else gate.name)
        else:
            seen = set(old.detail.splitlines())
            fresh = [line for line in gate.detail.splitlines() if line not in seen]
            new.append(f"{gate.name} (changed): " + "\n".join(fresh or [gate.detail]))
    return new, unchanged


def _bounded(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[: max_chars - 15] + "\n...[truncated]"


def retry_prompt(
    request: str,
    verdict: Verdict,
    attempt: int,
    max_chars: int = 1200,
    previous: Verdict | None = None,
    hunks: str = "",
    failure_output: str = "",
) -> str:
    """The prompt for ``attempt`` after ``verdict`` failed attempt ``attempt - 1``.

    With the verdict of the attempt before that (``previous``) only the difference is described in full; see the module
    docstring. ``hunks`` is what the last attempt changed; it is bounded here. ``failure_output`` is what the caller
    chose to say about the failing checks' output (a local model's summary); it is the only check output a prompt
    carries, and only when given.
    """
    if previous is None:
        body = (
            f"Attempt {attempt - 1} did not pass verification. Only these items are outstanding:\n"
            f"{verdict.failure_context(max_chars)}\n"
        )
    else:
        new, unchanged = _delta(verdict, previous)
        body = (
            f"Attempt {attempt - 1} did not pass verification. "
            f"Only what changed since attempt {attempt - 2} is detailed:\n"
        )
        body += (_bounded("\n".join(new), max_chars) if new else "no new failure") + "\n"
        if unchanged:
            body += (
                "Still outstanding, unchanged:\n"
                + _bounded("\n".join(unchanged), max_chars // 2)
                + "\n"
            )
    if hunks:
        body += (
            f"What attempt {attempt - 1} changed in the files:\n{_bounded(hunks, MAX_HUNK_CHARS)}\n"
        )
    if failure_output:
        if len(failure_output) > MAX_FAILURE_OUTPUT_CHARS:
            failure_output = failure_output[: MAX_FAILURE_OUTPUT_CHARS - 15] + "\n...[truncated]"
        body += f"Output of the failing checks:\n{failure_output}\n"
    return f"{request}\n\n{body}Fix them in the existing files, then stop."


def changed_hunks(workspace: RunWorkspace, old: str, new: str) -> str:
    """The unified diff of commit ``old`` to ``new`` in the run's clone (one line of context), or "" if git cannot say.

    It is what the provider itself wrote. No external diff driver or text conversion runs.
    """
    try:
        done = subprocess.run(
            [
                "git",
                *_hardened(workspace.path),
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--unified=1",
                old,
                new,
            ],
            cwd=str(workspace.path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_git_env(),
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def _outstanding(verdict: Verdict) -> tuple[tuple[str, str, str], ...]:
    """What is still wrong, as a value two attempts can be compared by: each gate that is not passing and not waived."""
    return tuple((g.name, g.state, g.detail) for g in _outstanding_gates(verdict))


def _agent_can_fix(gate: Gate) -> bool:
    """A gate the provider could do something about on another attempt.

    An unverified duplicates gate says the duplicate check did not run (no registry, or it could not index): that is
    Studio's configuration, so retrying only spends the cap and ends in a non-waivable ``retry_limit``. A *flagged*
    duplicate is a failure the agent fixes by reusing the existing function. The same holds for diagnostics: a new
    error is the agent's to fix, a language tool that timed out is not.
    """
    if gate.name in ("duplicates", "diagnostics") and gate.state == "unverified":
        return False  # a tool that did not finish is Studio's to sort out, not a change the agent can make
    return gate.state != "pass" and gate.name in AGENT_FIXABLE


# Gates that are unverified only because no check was named: no verification result exists for a claim to link to.
# The agent cannot supply a check the task never named, so that does not earn another attempt. A contract or a test the
# agent did not write is a different thing: the agent can write it, so it is retried here as it is when a check was
# named. A *failed* claim still earns an attempt.
_FOLLOWS_NO_NAMED_CHECK = frozenset({"claims"})


def _retriable(verdict: Verdict) -> bool:
    no_check = any(g.name == "named_check" and g.state != "pass" for g in verdict.gates)

    def worth_retrying(gate: Gate) -> bool:
        if no_check and gate.state == "unverified" and gate.name in _FOLLOWS_NO_NAMED_CHECK:
            return False
        return _agent_can_fix(gate) and gate.name not in verdict.waived

    return any(worth_retrying(g) for g in verdict.gates)


def _over(budget: TaskBudget, totals: Totals, *, spent: bool = True) -> str | None:
    """The reason the task may not start another attempt on account of tokens or spend, or None.

    ``spent=True`` is the question "is any budget left to start another attempt", so a total AT the cap answers yes,
    there is none. ``spent=False`` is "did the task go past its cap": a total exactly at the cap did not.

    A cap is enforceable only when every attempt reported its figure: a total over the attempts that did report is a
    lower bound, and a task that spent an unknown amount on the others is not known to be under the cap.
    """
    if budget.max_tokens is not None:
        if totals.entries and totals.measured_entries < totals.entries:
            return (
                f"token usage is known for {totals.measured_entries} of {totals.entries} attempt(s), "
                "so the token cap cannot be enforced"
            )
        if totals.measured_tokens is not None and (
            totals.measured_tokens >= budget.max_tokens
            if spent
            else totals.measured_tokens > budget.max_tokens
        ):
            return f"{totals.measured_tokens} tokens used, cap {budget.max_tokens}"
    if budget.max_estimated_usd is not None:
        if totals.entries and totals.estimated_entries < totals.entries:
            return (
                f"cost is known for {totals.estimated_entries} of {totals.entries} attempt(s), "
                "so the spend cap cannot be enforced"
            )
        if totals.estimated_usd is not None and (
            totals.estimated_usd >= budget.max_estimated_usd
            if spent
            else totals.estimated_usd > budget.max_estimated_usd
        ):
            return f"estimated spend {totals.estimated_usd:.4f} usd, cap {budget.max_estimated_usd}"
    return None


def run_task(
    adapter: ProviderAdapter,
    policy: Policy,
    workspace: RunWorkspace,
    request: str,
    budget: TaskBudget,
    evaluate: Callable[[int, RunOutcome, Capture], Verdict],
    store: EvidenceStore | None = None,
    model: str | None = None,
    task_id: str | None = None,
    prices_per_million: dict[str, float] | None = None,
    first_context: str = "",
    failure_output: Callable[[int], str] | None = None,
) -> TaskResult:
    """Run ``request`` for up to ``budget.max_attempts`` attempts.

    ``first_context`` (the symbol packet of ``context_packet``) is appended to the first attempt's prompt only.
    ``failure_output(n)``, when given, returns the text a retry prompt carries about what attempt ``n``'s failing checks
    printed ("" for none). It never reaches a verdict: it is asked for only to build the next prompt.
    """
    task_id = task_id or uuid.uuid4().hex[:12]
    # The id the harness gives this launched run, handed to the provider process so every authority
    # write it causes names it (a child of whichever run launched this one, if any).
    launch_id = new_run_id(task_id)
    ledger = SpendLedger()
    result = TaskResult("retry_limit", f"{budget.max_attempts} attempt(s) made and none passed")
    started = time.monotonic()
    name = getattr(adapter, "name", "provider")

    def note(kind: str, payload: dict) -> None:
        if store is not None:
            store.append(kind, payload)

    def finish(stop: str, reason: str) -> TaskResult:
        result.stop, result.reason, result.spend = stop, reason, ledger.for_task(task_id)
        if stop in ("retry_limit", "budget_exceeded"):
            note("provider", {"name": name, "stop_reason": stop, "detail": reason})
        return result

    def flag_over(number: int) -> None:
        """Record, and keep on the result, that the task is over a cap or has a cap it could not measure."""
        over = _over(budget, ledger.for_task(task_id), spent=False)
        if (
            over is None
            and budget.max_wall_s is not None
            and time.monotonic() - started > budget.max_wall_s
        ):
            over = f"wall time cap of {budget.max_wall_s:g}s passed while the attempt was judged"
        if over:
            result.over_budget = over
            note("note", {"attempt": number, "over_budget": over})

    previous: tuple[tuple[str, str, str], ...] | None = None
    repeated: str | None = None
    for number in range(1, budget.max_attempts + 1):
        totals_so_far = ledger.for_task(task_id)
        reason = _over(budget, totals_so_far)
        if reason:
            return finish("budget_exceeded", reason)
        remaining = (
            None if budget.max_wall_s is None else budget.max_wall_s - (time.monotonic() - started)
        )
        if remaining is not None and remaining <= 0:
            return finish("budget_exceeded", f"wall time cap of {budget.max_wall_s:g}s reached")
        timeout = (
            budget.attempt_timeout_s
            if remaining is None
            else min(budget.attempt_timeout_s, remaining)
        )
        if repeated:
            return finish("retry_limit", repeated)
        if number == 1:
            prompt = f"{request}\n\n{first_context}" if first_context else request
        else:
            last = result.attempts[-1]
            before = result.attempts[-2] if number > 2 else None
            prompt = retry_prompt(
                request,
                last.verdict,
                number,
                previous=before.verdict if before else None,
                # The first retry has nothing to be a delta of: the whole first attempt is on disk for the provider to
                # read. From the second retry on, what the last attempt changed is what its failure is about.
                hunks=(
                    changed_hunks(workspace, before.capture.commit, last.capture.commit)
                    if before
                    else ""
                ),
                failure_output=failure_output(number - 1) if failure_output else "",
            )
        calls = 0
        capped_calls = False

        def stop_check(event: ProviderEvent) -> str | None:
            nonlocal calls, capped_calls
            if event.kind == "tool_use":
                calls += 1
                if (
                    budget.max_tool_calls_per_attempt is not None
                    and calls > budget.max_tool_calls_per_attempt
                ):
                    capped_calls = True
                    return (
                        f"tool call cap of {budget.max_tool_calls_per_attempt} per attempt passed"
                    )
            return None

        try:
            outcome = run_mediated(
                adapter,
                RunSpec(prompt, workspace.path, model, timeout, run_id=launch_id),
                policy,
                stop_check=stop_check,
            )
        except (
            BaseException
        ) as exc:  # an interrupted task leaves a record that says so; nothing was promoted
            note(
                "provider",
                {
                    "name": name,
                    "stop_reason": "interrupted",
                    "detail": f"attempt {number}: {type(exc).__name__}",
                },
            )
            result.stop, result.reason, result.spend = (
                "interrupted",
                f"attempt {number} was interrupted",
                ledger.for_task(task_id),
            )
            raise
        # A cap this loop set is a budget stop, whatever words the stop carried. The provider adapter reports a stop
        # check as "stopped" with free text, and a wall-time cap as an ordinary timeout; neither may read as an
        # unknown stop that an owner could waive.
        if capped_calls:
            outcome.stop_reason = "budget_exceeded"
        elif (
            outcome.stop_reason == "timeout"
            and remaining is not None
            and remaining < budget.attempt_timeout_s
        ):
            outcome.stop_reason = "budget_exceeded"
            outcome.detail = f"wall time cap of {budget.max_wall_s:g}s reached. " + outcome.detail
        entry = entry_from_usage(
            task_id, number, outcome.usage, outcome.model or model, prices_per_million
        )
        ledger.add(entry)
        note("usage", entry.as_payload())
        note(
            "provider",
            {
                "name": name,
                "stop_reason": outcome.stop_reason,
                "detail": outcome.detail,
                "attempt": number,
                "version": outcome.provider_version,
                "model": outcome.model or model,
                "permission_mode": outcome.permission_mode,
                "tools_exposed": (
                    None if outcome.tools_exposed is None else list(outcome.tools_exposed)
                ),
                "isolation": outcome.isolation,
            },
        )
        cap = capture(workspace)
        verdict = evaluate(number, outcome, cap)
        result.attempts.append(Attempt(number, outcome, cap, verdict))
        if outcome.stop_reason == "unmediated":
            return finish("unmediated", outcome.detail)
        note(
            "note",
            {"attempt": number, "verdict": verdict.outcome, "stop_reason": outcome.stop_reason},
        )
        if capped_calls or outcome.stop_reason == "budget_exceeded":
            return finish("budget_exceeded", outcome.detail)
        if verdict.outcome in (PASS, PASS_BY_EXCEPTION):
            flag_over(number)
            return finish("passed", f"passed on attempt {number}")
        if not _retriable(verdict):
            # The task ends here without a pass, but an owner who waives a gap and promotes must still see, and be
            # stopped by, a cap the attempt went over.
            flag_over(number)
            return finish(
                "not_retriable",
                "nothing the agent can change is outstanding: " + verdict.failure_context(300),
            )
        # The retry prompt is built from what is outstanding. An attempt that fails with exactly what the one before it
        # failed with was told that and changed nothing that matters, and another attempt would be told the same again.
        # It is acted on at the top of the next attempt, after the caps, so a cap that is reached is still what stops it.
        outstanding = _outstanding(verdict)
        if outstanding == previous:
            repeated = (
                f"attempt {number} failed exactly as attempt {number - 1} did, so another would be asked the same thing: "
                + verdict.failure_context(300)
            )
        previous = outstanding
    totals_now = ledger.for_task(task_id)
    reason = _over(budget, totals_now)
    return finish("budget_exceeded", reason) if reason else finish("retry_limit", result.reason)
