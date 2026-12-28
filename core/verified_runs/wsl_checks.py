"""Run provider-written verification code behind a WSL bubblewrap boundary."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from math import ceil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath

from core.verified_runs.proc import BoundedRun, OutputWindow, kill_tree, log_label
from core.verified_runs.protected_checks import (
    IsolatedRun,
    IsolationUnavailable,
    _container_argv,
)
from core.verified_runs.provider_container import _snapshot
from core.verified_runs.wsl_boundary import BOUNDARY_PROBE

_DISTRO = re.compile(r"^[A-Za-z0-9._-]+$")
_LOG = logging.getLogger(__name__)
_MEMORY_LIMIT = 1024 * 1024 * 1024
_TASK_LIMIT = 128


def _resource_scope(command: Sequence[str], timeout_s: float) -> list[str]:
    """Put untrusted checks in a bounded Linux cgroup before bubblewrap starts."""
    return [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "-p",
        f"MemoryMax={_MEMORY_LIMIT}",
        "-p",
        "MemorySwapMax=0",
        "-p",
        f"TasksMax={_TASK_LIMIT}",
        "-p",
        "CPUQuota=200%",
        "-p",
        f"RuntimeMaxSec={max(1, ceil(timeout_s)) + 20}s",
        *command,
    ]


def _wsl(distro: str, *args: str) -> list[str]:
    if os.name != "nt" or not _DISTRO.fullmatch(distro):
        raise IsolationUnavailable("a valid WSL distro on Windows is required")
    executable = Path(os.environ.get("SystemRoot") or "C:/Windows") / "System32" / "wsl.exe"
    if not executable.is_file():
        raise IsolationUnavailable("wsl.exe is unavailable")
    return [str(executable), "-d", distro, "-e", *args]


def _linux_path(distro: str, path: Path) -> str:
    try:
        result = subprocess.run(
            _wsl(distro, "/usr/bin/wslpath", "-a", "-u", str(path.resolve())),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise IsolationUnavailable(f"WSL path translation failed: {exc}") from exc
    path_text = result.stdout.strip()
    if result.returncode or not path_text.startswith("/mnt/") or "\n" in path_text:
        raise IsolationUnavailable("WSL could not translate the check snapshot")
    return path_text


def _bwrap(stage: str, command: Sequence[str]) -> list[str]:
    return [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--cap-drop",
        "ALL",
        "--die-with-parent",
        "--new-session",
        "--ro-bind",
        "/usr",
        "/usr",
        "--ro-bind",
        "/lib",
        "/lib",
        "--ro-bind",
        "/lib64",
        "/lib64",
        "--dir",
        "/etc",
        "--dir",
        "/etc/ssl",
        "--ro-bind",
        "/etc/ssl/certs",
        "/etc/ssl/certs",
        "--ro-bind",
        "/etc/hosts",
        "/etc/hosts",
        "--ro-bind",
        "/etc/nsswitch.conf",
        "/etc/nsswitch.conf",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        stage,
        "/workspace",
        "--chdir",
        "/workspace",
        "--clearenv",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "PATH",
        "/usr/local/bin:/usr/bin:/bin",
        "--setenv",
        "PYTHONPATH",
        "/workspace",
        "--setenv",
        "PYTHONDONTWRITEBYTECODE",
        "1",
        "--setenv",
        "PYTHONUTF8",
        "1",
        "--",
        *command,
    ]


def _run_wsl_bounded(
    argv: Sequence[str],
    timeout_s: float,
    max_output: int,
    output_observer: Callable[[str], None] | None = None,
) -> BoundedRun:
    """Stream a bounded head and tail; WSL's relay cannot start suspended in a Windows job object."""
    started = time.monotonic()
    proc = subprocess.Popen(
        list(argv),
        cwd=tempfile.gettempdir(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    # Made here, in the calling thread: it reads the run's log sink, and the reader thread below only feeds it.
    window = OutputWindow(max_output, log_label(argv))
    read_errors: list[OSError] = []
    observer_failed = False

    def drain_output() -> None:
        nonlocal observer_failed
        assert proc.stdout is not None
        try:
            while chunk := proc.stdout.read(4096):
                window.feed(chunk)
                if output_observer is not None and not observer_failed:
                    try:
                        output_observer(chunk)
                    except Exception as exc:
                        _LOG.warning("WSL check output observer failed: %s", type(exc).__name__)
                        observer_failed = True
        except OSError as exc:
            read_errors.append(exc)

    reader = threading.Thread(target=drain_output, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired as exc:
            raise IsolationUnavailable("WSL check process did not stop after timeout") from exc
    reader.join(timeout=20)
    if reader.is_alive():
        raise IsolationUnavailable("WSL check output stream did not close")
    if proc.stdout is not None:
        proc.stdout.close()
    if read_errors:
        raise IsolationUnavailable(f"WSL check output could not be read: {read_errors[0]}")
    if observer_failed:
        raise IsolationUnavailable("WSL check output observer failed")
    return BoundedRun(
        None if timed_out else proc.returncode,
        timed_out,
        window.text(),
        window.chars,
        round(time.monotonic() - started, 3),
    )


def run_isolated_wsl(
    source: Path,
    argv: Sequence[str],
    *,
    distro: str = "Ubuntu",
    timeout_s: float = 300,
    extra_files: Mapping[Path, str] | None = None,
    max_output: int = 4000,
    output_observer: Callable[[str], None] | None = None,
) -> IsolatedRun:
    """Run a check in a read-only snapshot with no Windows mounts or network."""
    if not source.is_dir():
        raise IsolationUnavailable(f"check source is not a directory: {source}")
    command = _container_argv(argv)
    if command[0] in {"python", "python3"}:
        command[0] = "/usr/bin/python3"
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="studio-wsl-check-") as temp:
            stage = Path(temp) / "workspace"
            _snapshot(source, stage)
            for host, target in (extra_files or {}).items():
                parts = PurePosixPath(target).parts
                if (
                    not isinstance(host, Path)
                    or host.is_symlink()
                    or not host.is_file()
                    or not target.startswith("/workspace/")
                    or ".." in parts
                    or "\\" in target
                    or ":" in target
                    or len(parts) < 3
                ):
                    raise IsolationUnavailable(
                        "an extra verification file has an invalid source or target"
                    )
                dest = stage.joinpath(*parts[2:])
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(host, dest)
            linux_stage = _linux_path(distro, stage)
            probe = subprocess.run(
                _wsl(
                    distro,
                    *_resource_scope(
                        _bwrap(linux_stage, ("/usr/bin/python3", "-c", BOUNDARY_PROBE)),
                        30,
                    ),
                ),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            if probe.returncode:
                raise IsolationUnavailable("WSL bubblewrap did not prove the check boundary")
            ran = _run_wsl_bounded(
                _wsl(distro, *_resource_scope(_bwrap(linux_stage, command), timeout_s)),
                timeout_s,
                max_output,
                output_observer,
            )
            return IsolatedRun(
                ran.exit_code,
                ran.timed_out,
                ran.output_tail,
                ran.output_chars,
                round(time.monotonic() - started, 3),
                "wsl-bwrap-no-network",
            )
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise IsolationUnavailable(f"WSL check could not run: {exc}") from exc
