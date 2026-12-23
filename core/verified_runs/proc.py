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

# The check is created suspended so it cannot spawn before it is in the job.
_CREATE_SUSPENDED = 0x00000004
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JobObjectExtendedLimitInformation = 9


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
    output_tail: str  # stdout and stderr together, last ``max_output`` characters
    output_chars: int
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
    return BoundedRun(
        None if timed_out else proc.returncode,
        timed_out,
        output[-max_output:],
        len(output),
        round(time.monotonic() - started, 3),
    )
