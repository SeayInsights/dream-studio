"""Running and ending child processes for the harness: one place for the tree kill and the bounded run."""

from __future__ import annotations

import contextlib
import contextvars
import os
import re
import signal
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

# The check is created suspended so it cannot spawn before it is in the job.
_CREATE_SUSPENDED = 0x00000004
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JobObjectExtendedLimitInformation = 9


# ---- bounded output: head, tail, and a marker that points at the whole log ---------------------------------------------

#: Takes the whole text of an output that was cut and its label; returns the name the full log is kept under, or None
#: when it could not be kept. Set for the length of a run by ``keep_full_logs``.
LogSink = Callable[[str, str], "str | None"]
_log_sink: contextvars.ContextVar[LogSink | None] = contextvars.ContextVar(
    "verified_run_log_sink", default=None
)
#: The most characters of one output handed to the sink. A longer one is kept up to here, and its file says so.
FULL_LOG_CHARS = 2_000_000
_HEAD_SHARE = 4  # the head is a quarter of the bounded text, the tail the rest
_MARKER_RESERVE = 140  # room for the truncation marker inside ``max_output``


@contextlib.contextmanager
def keep_full_logs(sink: LogSink) -> Iterator[None]:
    """For the length of the block, an output that has to be cut is first handed to ``sink`` (in the calling thread)."""
    token = _log_sink.set(sink)
    try:
        yield
    finally:
        _log_sink.reset(token)


def log_label(argv: Sequence[str]) -> str:
    """A short file-name-safe label for a command: its program name."""
    name = Path(str(argv[0])).name if argv else "command"
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")[:40] or "command"


class OutputWindow:
    """What the bound on a process's output keeps: the first characters and the last, never just the last.

    A failing run's cause is as often at the top (the first error, an import that failed) as at the bottom (the pytest
    summary), so a bound that keeps only the end loses half of it. When the output is longer than ``max_output`` the
    text is the head, a marker that says how much is missing and where the whole log was kept, and the tail. When it
    fits, the text is exactly the output. The whole output is kept only when a sink is set.
    """

    def __init__(self, max_output: int, label: str = "command") -> None:
        self.max_output = max(max_output, 0)
        reserve = min(_MARKER_RESERVE, self.max_output // 4)
        self._head_n = self.max_output // _HEAD_SHARE
        self._tail_n = self.max_output - self._head_n - reserve
        self._label = label
        self._sink = _log_sink.get() if self.max_output else None
        self._first = ""  # the first ``max_output`` characters: the whole output while it fits
        self._tail = ""
        self.chars = 0
        self._whole: list[str] = []
        self._whole_chars = 0

    def feed(self, chunk: str) -> None:
        self.chars += len(chunk)
        if self.max_output == 0:
            return
        if len(self._first) < self.max_output:
            self._first += chunk[: self.max_output - len(self._first)]
        self._tail = (self._tail + chunk)[-self._tail_n :] if self._tail_n else ""
        if self._sink is not None and self._whole_chars < FULL_LOG_CHARS:
            kept = chunk[: FULL_LOG_CHARS - self._whole_chars]
            self._whole.append(kept)
            self._whole_chars += len(kept)

    def text(self) -> str:
        """The bounded text. Calling it hands a cut output to the sink, so call it once, when the output has ended."""
        if self.max_output == 0:
            return ""
        if self.chars <= self.max_output:
            return self._first
        omitted = self.chars - self._head_n - len(self._tail)
        kept = None
        if self._sink is not None:
            whole = "".join(self._whole)
            if self._whole_chars < self.chars:
                whole += f"\n[... the log was longer than {FULL_LOG_CHARS} characters; the rest is not kept ...]\n"
            try:
                kept = self._sink(whole, self._label)
            except OSError:
                kept = None  # the log could not be stored; the marker says so, the run goes on
        where = f"full log kept as {kept}" if kept else "full log not kept"
        marker = f"\n[... {omitted} characters omitted; {where} ...]\n"
        return self._first[: self._head_n] + marker + self._tail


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


class _WindowsJob:
    """A job whose processes end when this handle closes. Breakaway is not allowed."""

    def __init__(self, handle: int) -> None:
        self._handle = handle

    def close(self) -> None:
        handle, self._handle = self._handle, 0
        if handle:
            with contextlib.suppress(OSError):
                _kernel32().CloseHandle(handle)


def _kernel32():
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    return kernel32


def _windows_job(proc: subprocess.Popen) -> _WindowsJob | None:
    """Assign a suspended process to a kill-on-close job. None if Windows refuses."""
    import ctypes
    from ctypes import wintypes

    kernel32 = _kernel32()
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    class _Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _Io(ctypes.Structure):
        _fields_ = [("n", ctypes.c_uint64)] * 6

    class _Extended(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _Basic),
            ("IoInfo", _Io),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        return None
    info = _Extended()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(
        handle,
        _JobObjectExtendedLimitInformation,
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        kernel32.CloseHandle(handle)
        return None
    if not kernel32.AssignProcessToJobObject(handle, wintypes.HANDLE(int(proc._handle))):
        kernel32.CloseHandle(handle)
        return None
    return _WindowsJob(int(handle))


def _resume_suspended(proc: subprocess.Popen) -> None:
    """Resume the primary thread of a process created with CREATE_SUSPENDED."""
    import ctypes
    from ctypes import wintypes

    kernel32 = _kernel32()
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    class _ThreadEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", ctypes.c_long),
            ("tpDeltaPri", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
        ]

    kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)]
    kernel32.Thread32First.restype = wintypes.BOOL
    kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)]
    kernel32.Thread32Next.restype = wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)
    entry = _ThreadEntry()
    entry.dwSize = ctypes.sizeof(_ThreadEntry)
    resumed = 0
    try:
        found = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while found:
            if entry.th32OwnerProcessID == proc.pid:
                thread = kernel32.OpenThread(0x0002, False, entry.th32ThreadID)
                if thread:
                    kernel32.ResumeThread(thread)
                    kernel32.CloseHandle(thread)
                    resumed += 1
            found = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        if snapshot:
            kernel32.CloseHandle(snapshot)
    if resumed == 0:
        proc.kill()
        raise OSError(f"could not resume process {proc.pid}")


def _end_group(proc: subprocess.Popen) -> None:
    """End whatever the check left in its session. A group that is already empty is ignored."""
    with contextlib.suppress(OSError, ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)


@dataclass(frozen=True)
class BoundedRun:
    exit_code: int | None  # None when the process was killed on the timeout
    timed_out: bool
    # stdout and stderr together. Within ``max_output`` characters the whole output; beyond it the head, a marker that
    # says how much was omitted and where the full log is kept, and the tail (see ``OutputWindow``).
    output_tail: str
    output_chars: int  # the length of the whole output
    duration_s: float


def _popen(argv: Sequence[str], cwd: Path, env: Mapping[str, str], creationflags: int | None):
    kwargs: dict = {}
    if creationflags is not None:
        kwargs["creationflags"] = creationflags
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(
        list(argv),
        cwd=str(cwd),
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        **kwargs,
    )


def run_bounded(
    argv: Sequence[str],
    cwd: Path,
    env: Mapping[str, str],
    timeout_s: float,
    max_output: int = 4000,
) -> BoundedRun:
    """Run ``argv`` (no shell) to the end or the timeout.

    On a timeout the tree is killed. When the check itself exits, a child it started is
    ended too: on Windows by closing a job that dies with its handle, and on POSIX by
    signalling the check's process group. A POSIX child that has started its own session
    is not in that group. This does not sandbox the check.
    """
    started = time.monotonic()
    proc = None
    job: _WindowsJob | None = None
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED | _CREATE_BREAKAWAY_FROM_JOB
        try:
            proc = _popen(argv, cwd, env, flags)
        except OSError:
            proc = _popen(argv, cwd, env, subprocess.CREATE_NEW_PROCESS_GROUP | _CREATE_SUSPENDED)
    else:
        proc = _popen(argv, cwd, env, None)
    timed_out = False
    output = ""
    try:
        if os.name == "nt":
            job = _windows_job(proc)
            _resume_suspended(proc)
        try:
            output, _ = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(proc)
            try:
                output, _ = proc.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                output = ""
    finally:
        if job is not None:
            job.close()
        elif os.name != "nt" and proc is not None:
            _end_group(proc)
    output = output or ""
    window = OutputWindow(max_output, log_label(argv))
    window.feed(output)
    return BoundedRun(
        None if timed_out else proc.returncode,
        timed_out,
        window.text(),
        window.chars,
        round(time.monotonic() - started, 3),
    )
