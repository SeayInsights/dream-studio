"""Run a verification command against the captured tree and record what happened (work order 0db2a9e5).

Dream Studio runs the checks; the provider does not. A check runs in the run's own clone, at the tree that was captured,
and its result is bound to that tree hash so a result for one tree cannot support a claim about another.

Studio-managed calls use a disposable Docker or WSL snapshot with no host mounts or network.
Direct legacy calls can still select the host runner for diagnostic use, and record
``isolation: none``; the admission gate refuses those results.

A command that checks nothing does not pass. pytest exits 5 when it collected no tests, and a run that changes a tracked
file of the tree it was asked to check is not a check of that tree.
"""

from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Sequence

from core.verified_runs.isolation import _git_env
from core.verified_runs.proc import run_bounded
from core.verified_runs.protected_checks import (
    DEFAULT_IMAGE,
    IsolationUnavailable,
    run_isolated,
)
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


def _backend_args(backend: str, distro: str) -> dict[str, str]:
    return {"backend": backend, "wsl_distro": distro} if backend != "docker" else {}


# pytest's closing line, e.g. "1 failed, 2 passed, 1 skipped, 1 warning in 0.05s" (with or without "=" rules around it).
#   pytest 9 adds "3 subtests passed" to it, so a count may be two words: "1 passed, 3 subtests passed in 0.78s".
_PYTEST_SUMMARY = re.compile(
    r"^[= ]*((?:\d+ (?:subtests )?[A-Za-z]+(?: \([^)]*\))?(?:, )?)+) in [\d.:]+s\b"
)
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")  # colour codes, if the command asked pytest for colour


def pytest_outcome(output_tail: str) -> dict[str, int] | None:
    """The counts on pytest's own final line, or None when that line is not there.

    Only the last non-empty line is read. The word "passed" elsewhere in the output (a warning, a test's own print) is
    not a result. A count of subtests is kept under its two words (``"subtests passed"``), apart from the tests.
    """
    lines = [line for line in _ANSI.sub("", output_tail).splitlines() if line.strip()]
    if not lines:
        return None
    found = _PYTEST_SUMMARY.match(lines[-1].strip())
    if not found:
        return None
    counts: dict[str, int] = {}
    for part in found.group(1).split(", "):
        number, word = part.split(" ", 1)
        words = word.split(" ")
        counts[" ".join(words[:2]) if words[0] == "subtests" and len(words) > 1 else words[0]] = (
            int(number)
        )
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


_VALUE_SHORT = frozenset(
    "kmpcoWrn"
)  # short pytest options that take a value; the rest of the word is that value


def _without_verbosity_and_colour(args: Sequence[str]) -> list[str]:
    """``args`` without pytest's own quiet, verbose and colour options, which this runner sets itself.

    A second ``-q`` makes pytest print no closing summary line, and the check is then refused for want of one; colour
    puts escape codes in it. ``-xq`` loses only its ``q``, and the value of an option that takes one (``-k``, ``-m``,
    ``-p``...) is left as written.
    """
    kept: list[str] = []
    skip_value = False
    for arg in args:
        if skip_value:
            skip_value = False
            continue
        if arg in ("--quiet", "--verbose") or arg.startswith("--color="):
            continue
        if arg == "--color":
            skip_value = True
            continue
        if arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            word = "-"
            for index, char in enumerate(arg[1:], 1):
                if char in _VALUE_SHORT:
                    word += arg[index:]
                    break
                if char not in "qv":
                    word += char
            if word != "-":
                kept.append(word)
            continue
        kept.append(arg)
    return kept


def pytest_argv(*nodes: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "pytest",
        *_without_verbosity_and_colour(nodes),
        "-q",
        "--color=no",
        "-p",
        "no:cacheprovider",
    ]


# A file whose bytes decide what pytest collects or how it exits. A change to one of these is a change to the
# scorer, so the candidate's copy is not what the check runs.
_SCORER_LEAVES = frozenset(
    {
        "conftest.py",
        "pytest.ini",
        ".pytest.ini",  # pytest reads this one too
        "pytest.toml",  # and these two, from pytest 9
        ".pytest.toml",
        "tox.ini",
        "pytest.py",
    }
)


def _pytest_settings(leaf: str, text: str) -> object:
    """What a setup.cfg or pyproject.toml says to pytest, parsed, or the whole text when it cannot be parsed.

    Read as the file's own format, not by looking for a header line: a header followed by a comment, a spaced or
    quoted ``[ tool . pytest ]``, and dotted keys under ``[tool]`` are all the same configuration to pytest and none of
    them looks like ``[tool.pytest``. A file that does not parse stands for itself, so any change to it counts.
    """
    if leaf == "pyproject.toml":
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return text
        tool = data.get("tool")
        return tool.get("pytest") if isinstance(tool, dict) else None
    parser = configparser.RawConfigParser(strict=False)
    try:
        parser.read_string(text)
    except configparser.Error:
        return text
    return {
        name: dict(parser.items(name))
        for name in parser.sections()
        if name in {"tool:pytest", "pytest"}
    }


def changed_scorer_paths(workspace: Path, base_commit: str, head: str) -> list[str]:
    """Paths whose scorer bytes differ between ``base_commit`` and ``head``.

    ``conftest.py``, every pytest ini or toml file name, ``tox.ini`` and a ``pytest.py`` module count on any change.
    ``pyproject.toml`` and ``setup.cfg`` count only when their pytest settings differ, so an unrelated
    project-metadata edit is not a scorer edit.
    """
    listed = _git(workspace, "diff", "--name-only", "--no-renames", "-z", base_commit, head)
    names = [name for name in listed.split("\0") if name]
    chosen: list[str] = []
    for name in names:
        leaf = name.replace("\\", "/").rsplit("/", 1)[-1]
        if leaf in _SCORER_LEAVES:
            chosen.append(name)
            continue
        if leaf not in {"pyproject.toml", "setup.cfg"}:
            continue
        base_blob = _blob(workspace, f"{base_commit}:{name}")
        head_blob = _blob(workspace, f"{head}:{name}")
        base_text = base_blob.decode("utf-8", "replace") if base_blob is not None else ""
        head_text = head_blob.decode("utf-8", "replace") if head_blob is not None else ""
        if _pytest_settings(leaf, base_text) != _pytest_settings(leaf, head_text):
            chosen.append(name)
    return chosen


def _blob(workspace: Path, spec: str) -> bytes | None:
    done = subprocess.run(
        ["git", "show", spec],
        cwd=str(workspace),
        capture_output=True,
        env=_git_env(),
        check=False,
    )
    if done.returncode != 0:
        return None
    return done.stdout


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


def _judge(
    ran: Any,
    modified: list[str],
    after_tree: str,
    tree_hash: str,
    timeout_s: float,
    argv: Sequence[str],
) -> tuple[bool, list[str]]:
    """Whether this execution is a pass, and the notes that say why it is not."""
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
    if after_tree != tree_hash:
        passed = False
        notes.append(
            f"the command moved the workspace to tree {after_tree}; the result is not for the captured tree"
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
            elif (
                counts.get("failed", 0)
                or counts.get("error", 0)
                or counts.get("errors", 0)
                or counts.get("subtests failed", 0)
            ):
                passed = False
                notes.append(
                    "pytest exited 0 but its own summary reports failures or errors; something changed its exit code"
                )
    return passed, notes


def _overlay_base_scorer(
    copy: Path, base_commit: str, paths: Sequence[str]
) -> dict[str, bytes | None]:
    """Write the base blob of each scorer path into ``copy``. A path absent at the base is removed."""
    written: dict[str, bytes | None] = {}
    for name in paths:
        blob = _blob(copy, f"{base_commit}:{name}")
        dest = copy / name
        if blob is None:
            if dest.is_file():
                dest.unlink()
            written[name] = None
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob)
        written[name] = blob
    return written


def _command_edits(copy: Path, written: dict[str, bytes | None]) -> list[str]:
    """Tracked changes other than the scorer files this harness just restored."""
    names = [name for name in _git(copy, "diff", "--name-only", "-z", "HEAD").split("\0") if name]
    edits = [name for name in names if name not in written]
    for name, blob in written.items():
        dest = copy / name
        current = dest.read_bytes() if dest.is_file() else None
        if current != blob:
            edits.append(name)
    others = _git(copy, "ls-files", "--others", "--exclude-standard", "-z")
    edits.extend(name for name in others.split("\0") if name)
    return edits


def _run_on_base_scorer(
    workspace: Path,
    argv: Sequence[str],
    check_id: str,
    tree_hash: str,
    covers: Sequence[str],
    purpose: str,
    timeout_s: float,
    extra_env: dict[str, str] | None,
    base_commit: str,
    paths: Sequence[str],
    isolated: bool,
    check_image: str | None,
    extra_files: dict[Path, str] | None,
    check_backend: str = "docker",
    wsl_distro: str = "Ubuntu",
) -> dict[str, Any]:
    """Run ``argv`` in a copy of the captured tree whose scorer files are the base blobs.

    The candidate's conftest, pytest config and pytest module are not executed. The payload stays bound to the
    captured tree and names the files taken from the base. Container isolation, when requested, applies to the copy.
    """
    parent = Path(tempfile.mkdtemp(prefix="studio-scorer-"))
    copy = parent / "tree"
    try:
        cloned = subprocess.run(
            [
                "git",
                "clone",
                "--local",
                "--no-hardlinks",
                "-q",
                str(workspace),
                str(copy),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_git_env(),
            check=False,
        )
        if cloned.returncode != 0:
            detail = (cloned.stderr or cloned.stdout or "git clone failed").strip()
            raise CheckError(f"the base scorer could not be prepared: {detail}")
        written = _overlay_base_scorer(copy, base_commit, paths)
        env = {name: os.environ[name] for name in ENV_NAMES if name in os.environ}
        env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", PROVIDER_ENV: "1"})
        env.update(extra_env or {})
        try:
            ran = (
                run_isolated(
                    copy,
                    argv,
                    image=check_image or DEFAULT_IMAGE,
                    timeout_s=timeout_s,
                    extra_files=extra_files,
                    **_backend_args(check_backend, wsl_distro),
                )
                if isolated
                else run_bounded(argv, copy, env, timeout_s)
            )
        except (OSError, IsolationUnavailable) as exc:
            raise CheckError(f"the command could not be started: {exc}") from exc
        modified = _command_edits(copy, written)
        after = _git(copy, "rev-parse", "HEAD^{tree}")
        passed, notes = _judge(ran, modified, after, tree_hash, timeout_s, argv)
        shown = ", ".join(paths[:5])
        notes.insert(
            0,
            "the candidate changed the scorer ("
            + shown
            + f"); this result used those files as they were at {base_commit[:12]}",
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
            "scorer_from": base_commit,
            "scorer_paths": list(paths),
        }
    finally:
        shutil.rmtree(parent, ignore_errors=True)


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
    base_commit: str | None = None,
    check_backend: str = "docker",
    wsl_distro: str = "Ubuntu",
) -> dict[str, Any]:
    """Run ``argv`` in ``workspace`` and return the payload of a ``check`` evidence entry.

    When ``base_commit`` is set and the captured tree changed a scorer file, the command runs in a copy that has
    the base bytes of those files. The candidate's copy is not the proof.
    """
    actual = _git(workspace, "rev-parse", "HEAD^{tree}")
    if actual != tree_hash:
        raise CheckError(
            f"the workspace is at tree {actual}, not the captured tree {tree_hash}; nothing was run"
        )
    if base_commit and runs_pytest(argv):
        head = _git(workspace, "rev-parse", "HEAD")
        paths = changed_scorer_paths(workspace, base_commit, head)
        if paths:
            return _run_on_base_scorer(
                workspace,
                argv,
                check_id,
                tree_hash,
                covers,
                purpose,
                timeout_s,
                extra_env,
                base_commit,
                paths,
                isolated,
                check_image,
                extra_files,
                check_backend,
                wsl_distro,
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
                **_backend_args(check_backend, wsl_distro),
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
    passed, notes = _judge(ran, modified, after, tree_hash, timeout_s, argv)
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
