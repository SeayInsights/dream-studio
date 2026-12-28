"""Parallel LLM grader execution for work-order verify.

WO-GF-WO-LIFECYCLE: split from ``core/work_orders/verify.py``. Holds the
subprocess-based grader spawning (via the provider-neutral runner), JSON-object
extraction from grader output, per-grader collection with retry, and the parallel
grader-set runner (mock-mode aware).

WO-GRADER-PROVIDER-NEUTRAL / -PROFILE-REGISTRY: the spawn provider is NOT hardcoded
here. Each grader role resolves its own provider profile via
``config.grader_profiles.resolve_grader_profile(role)`` and spawns through
``core.adapters.grader_runner`` — so which provider grades which role is config-driven
and inspectable (``describe_grader_selection``).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Any

from .verify_shared import (
    _MOCK_COMPLETION,
    _MOCK_CORRECTNESS,
    _MOCK_ENV,
    _MOCK_FALSIFICATION,
    _MOCK_MIGRATION,
    _MOCK_QUALITY,
    validate_grader_verdict,
)

# ── Parallel grader execution ───────────────────────────────────────────────────


def _spawn_grader(prompt: str, profile: dict[str, Any] | None = None) -> subprocess.Popen:  # type: ignore[type-arg]
    """Spawn a grader, feeding the prompt via stdin.

    The spawn argv is resolved by the provider-neutral ``core.adapters.grader_runner``
    from the given per-role provider ``profile`` (see
    ``config.grader_profiles.resolve_grader_profile``) — never a hardcoded vendor CLI.
    The prompt is delivered on stdin, never as an argv element (a real diff would
    overflow the Windows ~32K cmdline, WinError 206), written from a daemon thread so
    graders consume in parallel.
    """
    from core.adapters.grader_runner import spawn_grader

    return spawn_grader(prompt, profile)


def _extract_first_json_object(text: str) -> str | None:
    """Return the first balanced top-level JSON object substring, or None."""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]  # noqa: E203
    return None


# WO-FALSIFY-TIMEOUT: per-role collect budgets. The narrow-scope roles grade a
# diff against a fixed rule list; the falsification analyst has to reason over the
# WHOLE diff and enumerate worst reachable states per surface, so it needs a longer
# window. Its first live run timed out at the shared 360s on an ordinary multi-file
# diff — a grader that cannot finish on realistic input is dead capability exactly
# where the worst cases matter most.
_DEFAULT_COLLECT_TIMEOUT = 360
_ROLE_COLLECT_TIMEOUTS: dict[str, int] = {"falsification": 900}
# A retry after a transient miss gets a shorter window (the first call already
# consumed the operator's patience); still per-role so falsification can finish.
_DEFAULT_RETRY_TIMEOUT = 60
_ROLE_RETRY_TIMEOUTS: dict[str, int] = {"falsification": 300}

# Operator rule: run up to 20 attempts looking for one clean verdict.
#
# There was exactly ONE retry, and a timeout is what most often needs another. Measured
# across one session: four timeouts to one success, every one at the 360s collect budget,
# and each left a work order uncloseable behind an `independent_review: unreviewable`
# gate. A single retry on a flaky provider is not a retry policy, it is a coin flip.
_MAX_GRADER_ATTEMPTS = 20


def _attempt_limit() -> int:
    """Allow an operator to lower this run's call cap without widening the default."""
    value = os.environ.get("DS_GRADER_MAX_ATTEMPTS")
    if value is None:
        return _MAX_GRADER_ATTEMPTS
    try:
        limit = int(value)
    except ValueError as exc:
        raise ValueError("DS_GRADER_MAX_ATTEMPTS must be an integer from 1 to 20") from exc
    if not 1 <= limit <= _MAX_GRADER_ATTEMPTS:
        raise ValueError("DS_GRADER_MAX_ATTEMPTS must be an integer from 1 to 20")
    return limit


# ...AND A WALL-CLOCK CEILING, because the attempt count alone is not a budget. A grader
# whose every attempt times out at the 360s collect window consumes 20 x 360s = TWO HOURS
# on one role, and a work order runs several roles -- so a single degraded provider could
# stall one close for most of a day while reporting nothing. Measured on the close sweep of
# 2026-09-07: one verify took 656s to a clean verdict, and a second sat past the 20-minute
# mark on a role that kept timing out.
#
# The operator's rule is kept exactly: up to 20 attempts looking for one success. This bounds
# the TIME those attempts may take, so the policy stops being "retry until the afternoon is
# gone". Whichever ceiling is reached first ends the retrying, and the result says which --
# a stall reported as a stall is actionable, where a stall reported as nothing is not.
_MAX_GRADER_RETRY_SECONDS = 1800

# A TIMEOUT keeps the FULL budget on every attempt. The retry budget exists for a
# formatting flake, where the model answered promptly with the wrong shape and a short
# second look suffices. Applying it to a timeout is backwards: the call ran out of time,
# so the retry was handed LESS time (60s against the 360s that already expired) and was
# near-certain to expire too. That inversion is why four timeouts in a row never
# recovered.
_TIMEOUT_MARKERS = ("timed out", "TimeoutExpired", "timeout")


def role_collect_timeout(role: str | None) -> int:
    """Collect budget for a grader role (see _ROLE_COLLECT_TIMEOUTS)."""
    return _ROLE_COLLECT_TIMEOUTS.get(role or "", _DEFAULT_COLLECT_TIMEOUT)


def role_retry_timeout(role: str | None) -> int:
    """Retry budget for a grader role (see _ROLE_RETRY_TIMEOUTS)."""
    return _ROLE_RETRY_TIMEOUTS.get(role or "", _DEFAULT_RETRY_TIMEOUT)


def _collect_grader(proc: subprocess.Popen, timeout: int = _DEFAULT_COLLECT_TIMEOUT) -> dict[str, Any]:  # type: ignore[type-arg]
    try:
        feeder = getattr(proc, "_ds_feeder", None)
        if feeder is not None:
            feeder.join(timeout=120)
            # The feeder thread already wrote AND closed proc.stdin. Detach it so
            # communicate() does not touch stdin again: on posix, communicate() flushes
            # self.stdin, and flushing an already-closed pipe raises
            # ValueError("I/O operation on closed file") — which turned every grader-spawn
            # test red on Linux full-ci while Windows' thread-based communicate() tolerated
            # it. Nulling stdin makes communicate() skip stdin entirely (WO-MAINRED-GRADER-IO).
            proc.stdin = None
        stdout, _ = proc.communicate(timeout=timeout)
        output = stdout.strip()
        # T1: empty/whitespace-only output → unreviewable, not a hard failure.
        # Graders sometimes return nothing when the model is busy or the prompt
        # is truncated — treat as unreviewable so close_work_order is not blocked.
        if not output:
            return {"unreviewable": True, "reason": "grader_no_summary"}
        # Strip leading/trailing fences when the entire output is a fenced block.
        if output.startswith("```"):
            lines = output.splitlines()
            output = "\n".join(ln for ln in lines if not ln.strip().startswith("```")).strip()
        # Fast path: clean JSON.
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            pass
        # Slow path: prose prefix or trailing text — extract first balanced object.
        candidate = _extract_first_json_object(output)
        if candidate is not None:
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                pass
        raise ValueError(f"Grader returned non-JSON.\nRaw:\n{stdout[:500]}")
    except ValueError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Grader failed: {exc}")


def _retry_budget_exhausted(started: float, attempts: int) -> str | None:
    """Which ceiling stopped the retrying, or None while there is still room.

    Both paths call this so they cannot drift: the parallel WO-verify path and the
    conformance path retried identically by copy, which is how a fix to one has previously
    missed the other.
    """
    limit = _attempt_limit()
    if attempts >= limit:
        return f"attempt ceiling reached ({limit} attempts)"
    elapsed = time.monotonic() - started
    if elapsed >= _MAX_GRADER_RETRY_SECONDS:
        return (
            f"time ceiling reached ({int(elapsed)}s of {_MAX_GRADER_RETRY_SECONDS}s)"
            f" after {attempts} attempt(s)"
        )
    return None


#: Provider responses meaning "not now, and not for a while". A re-spawn cannot conjure
#: quota any more than it can conjure a missing binary, so these are NOT retryable.
#: Measured 2026-09-07: five work orders in one close sweep came back `unreviewable` with
#: the raw body "You've hit your session limit - resets 5pm (America/New_York)", and the
#: retry policy spent attempts on every one of them. Twenty attempts against a limit that
#: resets in hours is not a recovery strategy, it is a way to turn a clear answer into a
#: slow one.
_QUOTA_MARKERS = (
    "session limit",
    "usage limit",
    "rate limit",
    "quota",
    "too many requests",
    "429",
)


def quota_exhausted(result: dict[str, Any]) -> bool:
    """True when the provider said it is out of capacity rather than failing to answer."""
    blob = f"{result.get('_grader_error', '')} {result.get('raw', '')}".lower()
    return any(marker in blob for marker in _QUOTA_MARKERS)


#: Provider replies meaning "this input is larger than the model accepts". The same prompt
#: sent again is the same size, so a retry cannot succeed. Measured 2026-12-22: a work order
#: spanning 1592 files drew "Prompt is too long" from three graders and each was re-sent 20
#: times, ending as an unreviewable verdict that never said the input was the problem.
_PROMPT_SIZE_MARKERS = (
    "prompt is too long",
    "prompt too long",
    "input is too long",
    "context length",
    "context window",
    "maximum context",
    "too many tokens",
)


def prompt_rejected_for_size(result: dict[str, Any]) -> bool:
    """True when the provider refused the input for its size rather than failing to answer."""
    blob = f"{result.get('_grader_error', '')} {result.get('raw', '')}".lower()
    return any(marker in blob for marker in _PROMPT_SIZE_MARKERS)


def _should_retry(result: dict[str, Any]) -> bool:
    """A grader miss is retryable when it is unreviewable (empty output) OR non-JSON
    (_grader_error) — both are transient LLM formatting flakes a fresh call usually
    resolves. A structurally-absent CLI (grader_cli_unavailable) is NOT retryable: a
    re-spawn cannot conjure a missing binary. Neither is an exhausted provider quota, for
    exactly the same reason -- and unlike a missing binary it arrives looking like an
    ordinary non-JSON reply, which is how it consumed retries unnoticed."""
    needs = result.get("unreviewable") or result.get("_grader_error")
    if not needs:
        return False
    if result.get("reason") == "grader_cli_unavailable":
        return False
    return not quota_exhausted(result) and not prompt_rejected_for_size(result)


def _retry_grader_once(
    prompt: str,
    profile: dict[str, Any] | None,
    *,
    timeout: int = _DEFAULT_RETRY_TIMEOUT,
) -> dict[str, Any] | None:
    """Re-spawn + collect one grader once; return the clean retry verdict, or None if the
    retry also missed. The single shared retry step (WO-GRADER-RETRY-NONJSON) used by both
    the parallel WO-verify path and the conformance suite so they exercise identical retry
    semantics (gap 2bbed8d8)."""
    try:
        retry_proc = _spawn_grader(prompt, profile)
        retry_result = _collect_grader(retry_proc, timeout=timeout)
        if not retry_result.get("unreviewable") and not retry_result.get("_grader_error"):
            return retry_result
    except Exception:
        pass  # keep the caller's original result on retry failure
    return None


def collect_grader_with_retry(
    prompt: str, profile: dict[str, Any] | None = None, *, role: str | None = None
) -> dict[str, Any]:
    """Spawn one grader, collect it, and apply the single transient-miss retry.

    The retry-owning code path the conformance suite drives (gap 2bbed8d8): a non-JSON
    first reply is re-spawned once and only a clean retry replaces it. Shares
    ``_retry_grader_once`` with the parallel WO-verify path so both retry identically.
    ``role`` selects the per-role collect/retry budget (WO-FALSIFY-TIMEOUT) so this
    path and the parallel path give a role the same window.
    """
    _attempt_limit()
    try:
        proc = _spawn_grader(prompt, profile)
    except FileNotFoundError:
        return {
            "unreviewable": True,
            "reason": "grader_cli_unavailable",
            "_grader_error": "grader provider not available on this host",
        }
    try:
        result = _collect_grader(proc, timeout=role_collect_timeout(role))
    except Exception as exc:
        result = {"_grader_error": str(exc)}

    # Up to _MAX_GRADER_ATTEMPTS looking for one clean verdict, rather than the single
    # retry this had. The budget for each attempt depends on HOW the previous one missed:
    # a timeout gets the full collect window again, because it ran out of time and handing
    # it less is the inversion that made four consecutive timeouts unrecoverable; a
    # formatting flake gets the shorter retry window, which is what that budget is for.
    attempts = 1
    started = time.monotonic()
    stopped_by: str | None = None
    while _should_retry(result):
        stopped_by = _retry_budget_exhausted(started, attempts)
        if stopped_by is not None:
            break
        timed_out = any(m in str(result.get("_grader_error", "")) for m in _TIMEOUT_MARKERS)
        budget = role_collect_timeout(role) if timed_out else role_retry_timeout(role)
        retry = _retry_grader_once(prompt, profile, timeout=budget)
        attempts += 1
        if retry is not None:
            result = retry
            stopped_by = None
            break

    # Say how many attempts it took, and which ceiling ended it. A verdict that needed 11
    # tries and one that landed first time are different facts about provider health, and
    # collapsing them hides a degrading provider until it fails outright. A run that gave up
    # says so: a stall reported as a stall is actionable, a stall reported as nothing is not.
    if attempts > 1 or stopped_by:
        result = dict(result)
        result["grader_attempts"] = attempts
        if stopped_by:
            result["grader_retry_stopped_by"] = stopped_by
    return result


def _probe_unreachable_providers(
    profiles: dict[str, dict[str, Any] | None],
) -> dict[str, dict[str, Any]]:
    """Role -> probe outcome for every role whose provider failed the liveness probe.

    Each distinct provider is asked once, concurrently, however many roles share it.
    """
    from concurrent.futures import ThreadPoolExecutor

    from core.adapters.grader_runner import probe_enabled, probe_grader

    if not probe_enabled():
        return {}
    by_provider: dict[str, list[str]] = {}
    for role, profile in profiles.items():
        if profile is not None:
            by_provider.setdefault(json.dumps(profile, sort_keys=True, default=str), []).append(
                role
            )
    if not by_provider:
        return {}
    keys = list(by_provider)
    with ThreadPoolExecutor(max_workers=len(keys)) as pool:
        outcomes = list(pool.map(lambda k: probe_grader(profiles[by_provider[k][0]]), keys))
    return {
        role: outcome
        for key, outcome in zip(keys, outcomes)
        if not outcome["ok"]
        for role in by_provider[key]
    }


def _run_graders_parallel(
    prompts: dict[str, str],
) -> dict[str, dict[str, Any]]:
    """Spawn all graders in parallel via Popen, collect results."""
    if os.environ.get(_MOCK_ENV):
        mocks: dict[str, dict[str, Any]] = {
            "completion": _MOCK_COMPLETION.copy(),
            "correctness": _MOCK_CORRECTNESS.copy(),
            "quality": _MOCK_QUALITY.copy(),
        }
        if "migration" in prompts:
            mocks["migration"] = _MOCK_MIGRATION.copy()
        if "falsification" in prompts:
            mocks["falsification"] = _MOCK_FALSIFICATION.copy()
        return mocks

    _attempt_limit()
    # Spawn each grader through its per-role provider profile
    # (config.grader_profiles.resolve_grader_profile). When the resolved provider is
    # absent (CI, or any host without it) Popen raises FileNotFoundError, and an
    # unresolvable role raises UnresolvableGraderProfile — treat either as unreviewable
    # rather than aborting the whole verify (the post-merge main-red on WO-FIX-VERIFY-GATE).
    # It flows through the existing unreviewable path (no false-done: unreviewable never
    # certifies).
    from config.grader_profiles import UnresolvableGraderProfile, resolve_grader_profile

    procs: dict[str, subprocess.Popen[str] | None] = {}
    profiles: dict[str, dict[str, Any] | None] = {}
    for name in prompts:
        try:
            profiles[name] = resolve_grader_profile(name)
        except UnresolvableGraderProfile:
            profiles[name] = None
    # One short question per distinct provider BEFORE the long run: a provider that never
    # answers otherwise costs the full collect budget on every attempt, then reports a bare
    # timeout. A role whose provider fails the probe is unreviewable now, with the cause.
    unreachable = _probe_unreachable_providers(profiles)
    for name, prompt in prompts.items():
        if profiles[name] is None or name in unreachable:
            procs[name] = None
            continue
        try:
            procs[name] = _spawn_grader(prompt, profiles[name])
        except FileNotFoundError:
            procs[name] = None
            profiles[name] = None
    results: dict[str, dict[str, Any]] = {}
    for name, proc in procs.items():
        if name in unreachable:
            outcome = unreachable[name]
            results[name] = {
                "unreviewable": True,
                "reason": (
                    "grader_cli_unavailable"
                    if outcome["cause"] == "not_installed"
                    else "grader_probe_failed"
                ),
                "_grader_error": outcome["message"],
            }
            continue
        if proc is None:
            results[name] = {
                "unreviewable": True,
                "reason": "grader_cli_unavailable",
                "_grader_error": "grader provider not available on this host",
            }
            continue
        try:
            result = _collect_grader(proc, timeout=role_collect_timeout(name))
        except Exception as exc:
            # Grader failure is non-fatal; return a safe default so the rest proceeds.
            result = {"_grader_error": str(exc)}
        # Retry once on a transient grader miss — empty output (unreviewable) OR
        # non-JSON output (_grader_error, e.g. the grader replied in prose). Both
        # are LLM formatting flakes a fresh call usually resolves; without the
        # non-JSON retry a prose reply defaults the score to 0.0 and false-FAILs
        # the WO (WO-GRADER-RETRY-NONJSON — WO-GAP-DEDUPE-CLASS needed 3 manual
        # verify runs). The retry step is shared with the conformance suite so both
        # paths retry identically (gap 2bbed8d8).
        # SAME POLICY AS THE SERIAL PATH. This had a single retry while
        # collect_grader_with_retry gained twenty, and THIS is the path a live
        # `ds work-order verify` takes -- so fixing only the other one would have left
        # every real verify on one coin flip. Fixed-in-one-branch-not-its-sibling is the
        # shape this session found four times; the loop is written out here rather than
        # shared only because the two paths carry different per-grader state.
        attempts = 1
        started = time.monotonic()
        stopped_by: str | None = None
        while _should_retry(result):
            stopped_by = _retry_budget_exhausted(started, attempts)
            if stopped_by is not None:
                break
            timed_out = any(m in str(result.get("_grader_error", "")) for m in _TIMEOUT_MARKERS)
            budget = role_collect_timeout(name) if timed_out else role_retry_timeout(name)
            retry = _retry_grader_once(prompts[name], profiles.get(name), timeout=budget)
            attempts += 1
            if retry is not None:
                result = retry
                stopped_by = None
                break
        if attempts > 1 or stopped_by:
            result = dict(result)
            result["grader_attempts"] = attempts
            if stopped_by:
                result["grader_retry_stopped_by"] = stopped_by
        # gap 0a64cf8c: check real-mode grader output against the published per-role
        # contract in the LIVE path (not only in tests). Observability only — the
        # errors are attached as evidence; scoring keeps its own fallbacks so a
        # score-less-but-scorable verdict (e.g. {"passed": true}) is not rejected here.
        if not result.get("unreviewable") and not result.get("_grader_error"):
            schema_errors = validate_grader_verdict(result, role=name)
            if schema_errors:
                result["_schema_errors"] = schema_errors
        results[name] = result
    return results
