"""Running and ending child processes for the harness: one place for the tree kill and the bounded run."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence


def kill_tree(proc: subprocess.Popen) -> None:
    """End the process and everything it started. A process that already ended is left alone."""
    if proc.poll() is not None:
        return
    # Best effort by design: a process can end between the poll and the kill, and every caller reads the exit code
    # afterwards, which is where a process that survived would show.
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()


@dataclass(frozen=True)
class BoundedRun:
    exit_code: int | None  # None when the process was killed on the timeout
    timed_out: bool
    output_tail: str  # stdout and stderr together, last ``max_output`` characters
    output_chars: int
    duration_s: float


def run_bounded(
    argv: Sequence[str],
    cwd: Path,
    env: Mapping[str, str],
    timeout_s: float,
    max_output: int = 4000,
) -> BoundedRun:
    """Run ``argv`` (no shell) to the end or the timeout, killing the whole tree on a timeout."""
    popen_kwargs: dict = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    started = time.monotonic()
    proc = subprocess.Popen(
        list(argv),
        cwd=str(cwd),
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        **popen_kwargs,
    )
    timed_out = False
    try:
        output, _ = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc)
        try:
            output, _ = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            output = ""
    output = output or ""
    return BoundedRun(
        None if timed_out else proc.returncode,
        timed_out,
        output[-max_output:],
        len(output),
        round(time.monotonic() - started, 3),
    )
