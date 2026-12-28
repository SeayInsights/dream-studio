"""Running and ending child processes for the harness: one place for the tree kill and the bounded run."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import os
import re
import signal
import subprocess
import tempfile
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


# ---- optional: the same bounded run, contained by ``ds-rs`` --------------------------------------------------------------

#: ``0`` (or ``false``/``no``/``off``) never uses ``ds-rs``; ``1`` (or ``true``/``yes``/``on``) uses it whenever a binary
#: that knows ``contain`` is found; unset is ``_NATIVE_DEFAULT``. A missing or older binary is never an error: the run
#: is made here, exactly as it is without the variable.
NATIVE_CONTAIN_ENV = "DS_NATIVE_CONTAIN"
_NATIVE_DEFAULT = False
#: Seconds past ``timeout_s`` that ``ds-rs`` itself may take (start-up, reading the output back) before it is killed.
_NATIVE_GRACE_S = 30
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def native_contain_wanted() -> bool:
    flag = os.environ.get(NATIVE_CONTAIN_ENV, "").strip().lower()
    if flag in _TRUE:
        return True
    if flag in _FALSE:
        return False
    return _NATIVE_DEFAULT


@functools.lru_cache(maxsize=8)
def _binary_knows_contain(exe: str, mtime_ns: int) -> bool:
    """Whether this build of ``ds-rs`` has the ``contain`` command (an older one exits 2 on an unknown subcommand)."""
    try:
        done = subprocess.run(
            [exe, "contain", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and "--output" in done.stdout


def _native_binary() -> str | None:
    if not native_contain_wanted():
        return None
    from core.verified_runs import (
        native,
    )  # imported here: ``native`` imports modules that import this one

    exe = native.binary()
    if exe is None:
        return None
    try:
        mtime_ns = Path(exe).stat().st_mtime_ns
    except OSError:
        return None
    return exe if _binary_knows_contain(exe, mtime_ns) else None


def _decode(raw: bytes) -> str:
    """What ``Popen(text=True, encoding="utf-8", errors="replace")`` makes of the same bytes."""
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _run_native(
    exe: str, argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout_s: float
) -> tuple[int | None, bool, str] | None:
    """Run ``argv`` under ``ds-rs contain``: (exit code, timed out, output), or None when it could not be started.

    None means nothing was run and the caller does it here, so a check never runs twice. The answer has the shape
    of the Python path: the exit code is None on a timeout, a process ended by a signal is ``-signal`` (POSIX), a
    Windows exit code is the unsigned value, and stdout and stderr arrive as one stream with universal newlines.
    """
    spec = json.dumps(
        {"argv": [str(a) for a in argv], "cwd": str(cwd), "env": dict(env), "timeout_s": timeout_s}
    )
    own_env = {
        k: v
        for k, v in os.environ.items()
        if k in ("PATH", "PATHEXT", "SYSTEMROOT", "SystemRoot", "TEMP", "TMP")
    }
    with tempfile.TemporaryDirectory(prefix="ds-contain-") as tmp:
        out_file = Path(tmp) / "output"
        try:
            done = subprocess.run(
                [exe, "contain", "--output", str(out_file)],
                input=spec,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s + _NATIVE_GRACE_S,
                env=own_env,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        try:
            result = json.loads(done.stdout)
        except ValueError:
            return None
        if not isinstance(result, dict) or "timed_out" not in result:
            return None
        if result.get("output_error"):
            raise OSError(f"ds-rs contain could not hand the output back: {result['output_error']}")
        try:
            raw = out_file.read_bytes()
        except OSError as exc:
            raise OSError(f"ds-rs contain could not hand the output back: {exc}") from exc
    timed_out = bool(result["timed_out"])
    code = result.get("exit_code")
    if timed_out:
        code = None
    elif code is None:
        signal_number = result.get("signal")
        code = -int(signal_number) if signal_number else -1
    elif os.name == "nt":
        code = int(code) & 0xFFFFFFFF
    return code, timed_out, _decode(raw)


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

    With ``DS_NATIVE_CONTAIN`` on and a ``ds-rs`` that has ``contain``, the same run is made by that binary
    (``ds_native::contain``: a Job Object on Windows, a session of its own and a group kill on POSIX) and
    comes back as the same ``BoundedRun``; without either, it is made here.
    """
    started = time.monotonic()
    exe = _native_binary()
    if exe is not None:
        native_run = _run_native(exe, argv, cwd, env, timeout_s)
        if native_run is not None:
            code, timed_out, text = native_run
            window = OutputWindow(max_output, log_label(argv))
            window.feed(text)
            return BoundedRun(
                code, timed_out, window.text(), window.chars, round(time.monotonic() - started, 3)
            )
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
