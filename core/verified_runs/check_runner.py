"""Run a verification command against the captured tree and record what happened (work order 0db2a9e5).

Dream Studio runs the checks; the provider does not. A check runs in the run's own clone, at the tree that was captured,
and its result is bound to that tree hash so a result for one tree cannot support a claim about another.

Studio-managed calls use a disposable Docker snapshot with no host mounts or network.
Direct legacy calls can still select the host runner for diagnostic use, and record
``isolation: none``; the admission gate refuses those results.

A command that checks nothing does not pass. pytest exits 5 when it collected no tests, and a run that changes a tracked
file of the tree it was asked to check is not a check of that tree.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

from core.verified_runs.isolation import _git_env
from core.verified_runs.proc import run_bounded
from core.verified_runs.protected_checks import DEFAULT_IMAGE, IsolationUnavailable, run_isolated
from core.verified_runs.providers.base import PROVIDER_ENV

ENV_NAMES = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "SystemRoot",
    "COMSPEC",
    "WINDIR",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "HOMEDRIVE",
    "HOMEPATH",
    "LANG",
    "LC_ALL",
)


# pytest's closing line, e.g. "1 failed, 2 passed, 1 skipped, 1 warning in 0.05s" (with or without "=" rules around it).
_PYTEST_SUMMARY = re.compile(r"^[= ]*((?:\d+ [A-Za-z]+(?: \([^)]*\))?(?:, )?)+) in [\d.:]+s\b")


def pytest_outcome(output_tail: str) -> dict[str, int] | None:
    """The counts on pytest's own final line, or None when that line is not there.

    Only the last non-empty line is read. The word "passed" elsewhere in the output (a warning, a test's own print) is
    not a result.
    """
    lines = [line for line in output_tail.splitlines() if line.strip()]
    if not lines:
        return None
    found = _PYTEST_SUMMARY.match(lines[-1].strip())
    if not found:
        return None
    counts: dict[str, int] = {}
    for part in found.group(1).split(", "):
        number, word = part.split(" ", 1)
        counts[word.split(" ")[0]] = int(number)
    return counts


class CheckError(Exception):
    """A check was not run, with the reason (for example: the workspace is not at the captured tree)."""


def runs_pytest(argv: Sequence[str]) -> bool:
    """True when the command IS pytest: a program named pytest or ``-m pytest``, not a command that mentions the word
    (a ``python -c`` script, a file named after it), whose clean exit would otherwise be refused for want of a summary.
    """
    for index, arg in enumerate(argv):
        name = arg.replace("\\", "/").rsplit("/", 1)[-1].lower()
        for suffix in (".exe", ".cmd", ".bat"):
            name = name.removesuffix(suffix)
        if name in ("pytest", "py.test"):
            return True
        if arg == "-m" and index + 1 < len(argv) and argv[index + 1] == "pytest":
            return True
    return False


def pytest_argv(*nodes: str) -> list[str]:
    return [sys.executable, "-m", "pytest", *nodes, "-q", "-p", "no:cacheprovider"]


def _git(ws: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=str(ws),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
    )
    return done.stdout.strip()


def not_run_payload(
    check_id: str, argv: Sequence[str], tree_hash: str, reason: str
) -> dict[str, Any]:
    """The ``check`` entry for a check that could not be run. It is a failed check, so it cannot be left out of a verdict."""
    return {
        "check_id": check_id,
        "argv": list(argv),
        "purpose": "",
        "covers": [],
        "tree_hash": tree_hash,
        "exit_code": None,
        "passed": False,
        "timed_out": False,
        "duration_s": 0.0,
        "output_tail": "",
        "output_chars": 0,
        "tree_modified": [],
        "notes": [f"not run: {reason}"],
        "isolation": "none",
    }


def run_check(
    workspace: Path,
    argv: Sequence[str],
    check_id: str,
    tree_hash: str,
    covers: Sequence[str] = (),
    purpose: str = "",
    timeout_s: float = 300.0,
    extra_env: dict[str, str] | None = None,
    isolated: bool = False,
    check_image: str | None = None,
    extra_files: dict[Path, str] | None = None,
) -> dict[str, Any]:
    """Run ``argv`` in ``workspace`` and return the payload of a ``check`` evidence entry."""
    actual = _git(workspace, "rev-parse", "HEAD^{tree}")
    if actual != tree_hash:
        raise CheckError(
            f"the workspace is at tree {actual}, not the captured tree {tree_hash}; nothing was run"
        )
    env = {name: os.environ[name] for name in ENV_NAMES if name in os.environ}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", PROVIDER_ENV: "1"})
    env.update(extra_env or {})
    try:
        ran = (
            run_isolated(
                workspace,
                argv,
                image=check_image or DEFAULT_IMAGE,
                timeout_s=timeout_s,
                extra_files=extra_files,
            )
            if isolated
            else run_bounded(argv, workspace, env, timeout_s)
        )
    except (OSError, IsolationUnavailable) as exc:
        # The command does not exist or cannot be started (a missing program, or a .cmd shim with no shell). That is a
        # check that did not run, which the caller records as a failed check; it is not a crash of the whole run.
        raise CheckError(f"the command could not be started: {exc}") from exc
    modified = [n for n in _git(workspace, "diff", "--name-only", "HEAD").splitlines() if n]
    after = _git(workspace, "rev-parse", "HEAD^{tree}")
    notes: list[str] = []
    passed = ran.exit_code == 0 and not ran.timed_out
    if ran.timed_out:
        notes.append(f"killed after {timeout_s:g} seconds")
    if modified:
        passed = False
        notes.append(
            "the command changed tracked files of the tree it was checking: "
            + ", ".join(modified[:5])
        )
    if after != tree_hash:
        passed = False
        notes.append(
            f"the command moved the workspace to tree {after}; the result is not for the captured tree"
        )
    if runs_pytest(argv):
        if ran.exit_code == 5 or "no tests ran" in ran.output_tail:
            passed = False
            notes.append("no tests were collected, so nothing was checked")
        elif ran.exit_code == 0:
            counts = pytest_outcome(ran.output_tail)
            if counts is None:
                passed = False
                notes.append(
                    "pytest exited 0 but its closing summary line is not there, so the result is not trusted"
                )
            elif counts.get("passed", 0) < 1:
                passed = False
                notes.append(
                    "pytest exited 0 but reported no passed test (all skipped or deselected), so nothing was checked"
                )
            elif counts.get("failed", 0) or counts.get("error", 0) or counts.get("errors", 0):
                passed = False
                notes.append(
                    "pytest exited 0 but its own summary reports failures or errors; something changed its exit code"
                )
    return {
        "check_id": check_id,
        "argv": list(argv),
        "purpose": purpose,
        "covers": list(covers),
        "tree_hash": tree_hash,
        "exit_code": ran.exit_code,
        "passed": passed,
        "timed_out": ran.timed_out,
        "duration_s": ran.duration_s,
        "output_tail": ran.output_tail,
        "output_chars": ran.output_chars,
        "tree_modified": modified,
        "notes": notes,
        "isolation": ran.isolation if isolated else "none",
    }
