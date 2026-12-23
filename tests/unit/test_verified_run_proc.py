"""A check that exits does not leave the process it started running.

The job (Windows) or the process group (POSIX) is closed when ``run_bounded`` returns.
This is not a sandbox, and a POSIX child that starts its own session is not in the group.
"""

from __future__ import annotations

import os
import sys
import textwrap
import time
from pathlib import Path

import pytest

from core.verified_runs.proc import run_bounded

_CHECK = textwrap.dedent("""\
    import os, subprocess, sys
    from pathlib import Path

    pid_path = Path(sys.argv[1])
    code = "import time; time.sleep(60)"
    cmd = [sys.executable, "-c", code]
    if sys.platform == "win32":
        child = subprocess.Popen(
            cmd,
            creationflags=0x00000008,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        pid_path.write_text(str(child.pid))
    else:
        pid = os.fork()
        if pid == 0:
            devnull = os.open(os.devnull, os.O_RDWR)
            os.dup2(devnull, 0)
            os.dup2(devnull, 1)
            os.dup2(devnull, 2)
            os.execv(sys.executable, cmd)
        pid_path.write_text(str(pid))
    """)

_BREAKAWAY = textwrap.dedent("""\
    import subprocess, sys
    from pathlib import Path

    note = Path(sys.argv[1])
    try:
        subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            creationflags=0x01000000 | 0x00000008,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError:
        note.write_text("denied")
    else:
        note.write_text("broke")
    """)


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return code.value == 259
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _wait_until_dead(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


def test_a_check_that_exits_zero_does_not_leave_its_child_running(tmp_path: Path):
    script = tmp_path / "check.py"
    pid_file = tmp_path / "child.pid"
    script.write_text(_CHECK, encoding="utf-8")
    ran = run_bounded(
        [sys.executable, str(script), str(pid_file)],
        tmp_path,
        os.environ.copy(),
        timeout_s=20,
    )
    assert ran.timed_out is False
    assert ran.exit_code == 0, ran.output_tail
    pid = int(pid_file.read_text(encoding="utf-8"))
    assert _wait_until_dead(pid)


@pytest.mark.skipif(sys.platform != "win32", reason="the job object is Windows")
def test_a_windows_check_cannot_break_its_child_out_of_the_job(tmp_path: Path):
    script = tmp_path / "break.py"
    note = tmp_path / "note.txt"
    script.write_text(_BREAKAWAY, encoding="utf-8")
    ran = run_bounded(
        [sys.executable, str(script), str(note)],
        tmp_path,
        os.environ.copy(),
        timeout_s=20,
    )
    assert ran.exit_code == 0, ran.output_tail
    assert note.read_text(encoding="utf-8") == "denied"
