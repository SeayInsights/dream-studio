"""Run provider-written checks in a disposable container with no host mounts.

The Docker daemon is a trusted local prerequisite. Failure to create or inspect the
container is a failed verification, never a reason to execute the check on the host.
"""

from __future__ import annotations

import re
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, Mapping, Sequence

from core.verified_runs.proc import BoundedRun, run_bounded

DEFAULT_IMAGE = "dream-studio/verified-check:py312-v1"
_CONTAINER_ID = re.compile(r"^[a-f0-9]{12,64}$")
_IMAGE_ID = re.compile(r"^sha256:[a-f0-9]{64}$")
_MISSING_TEST_DEPENDENCY = re.compile(
    r"(?:ModuleNotFoundError|ImportError): No module named|cannot open shared object file"
)
_MISSING_CHECK_COMMAND = re.compile(
    r"(?:^|\n)bwrap: execvp [^\n]+: No such file or directory"
    r"|(?:^|\n)/usr/bin/python3: No module named [^\n]+"
)


def _watch_missing_check_output() -> tuple[set[str], Callable[[str], None]]:
    """Remember only diagnostic flags while the isolated runner streams bounded output."""
    found: set[str] = set()
    overlap = ""

    def observe(chunk: str) -> None:
        nonlocal overlap
        sample = overlap + chunk
        if _MISSING_TEST_DEPENDENCY.search(sample):
            found.add("dependency")
        if _MISSING_CHECK_COMMAND.search(sample):
            found.add("command")
        overlap = sample[-1024:]

    return found, observe


_LOG = logging.getLogger(__name__)


class IsolationUnavailable(RuntimeError):
    """The check could not be run behind the required boundary."""


@dataclass(frozen=True)
class IsolatedRun:
    exit_code: int | None
    timed_out: bool
    output_tail: str
    output_chars: int
    duration_s: float
    isolation: str = "docker-no-mount"


def _docker(*args: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise IsolationUnavailable(f"Docker could not run: {exc}") from exc
    if result.returncode:
        raise IsolationUnavailable(
            f"Docker {args[0]} failed: {(result.stderr or result.stdout).strip()[-500:]}"
        )
    return result


def _container_argv(argv: Sequence[str]) -> list[str]:
    if not argv:
        raise IsolationUnavailable("an empty check command cannot run")
    out = list(argv)
    executable = out[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if (
        executable in {"python", "python.exe", "python3", "python3.exe", "py", "py.exe"}
        or out[0] == sys.executable
    ):
        out[0] = "python"
    elif executable in {"pytest", "pytest.exe", "py.test", "py.test.exe"}:
        out[0:1] = ["python", "-m", "pytest"]
    elif PurePosixPath(out[0]).is_absolute() or PureWindowsPath(out[0]).is_absolute():
        # Either flavour: ``/bin/sh`` is a host path on Windows too, and ``C:\tools\x.exe`` on a POSIX host.
        raise IsolationUnavailable(f"host executable is not available in the container: {out[0]}")
    return out


def links_in(source: Path) -> list[str]:
    """Relative paths of every symbolic link and, on Windows, junction under ``source``, outside ``.git``.

    A check source holding one is refused: a link stands in for a folder or file that the copy into the container
    would follow or lose.
    """
    found: list[str] = []
    for candidate in source.rglob("*"):
        if ".git" in candidate.relative_to(source).parts[:1]:
            continue
        if candidate.is_symlink() or (
            hasattr(candidate, "is_junction") and candidate.is_junction()
        ):
            found.append(candidate.relative_to(source).as_posix())
    return found


def _ensure_image(image: str) -> None:
    if image != DEFAULT_IMAGE:
        _docker("image", "inspect", image)
        return
    try:
        inspected = subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise IsolationUnavailable(f"Docker image lookup failed: {exc}") from exc
    if inspected.returncode == 0:
        return
    dockerfile = Path(__file__).with_name("Dockerfile.check").read_text(encoding="utf-8")
    try:
        built = subprocess.run(
            ["docker", "build", "--pull=false", "-t", image, "-"],
            input=dockerfile,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise IsolationUnavailable(f"default verification image could not be built: {exc}") from exc
    if built.returncode:
        raise IsolationUnavailable(
            "default verification image build failed: " + (built.stderr or built.stdout)[-500:]
        )


def preflight_isolation(
    image: str = DEFAULT_IMAGE,
    *,
    backend: str = "docker",
    wsl_distro: str = "Ubuntu",
    source: Path | None = None,
    checks: Sequence[tuple[Sequence[str], float]] = (),
) -> None:
    """Raise ``IsolationUnavailable`` unless the selected check boundary can run.

    Called before a provider is started. A check that cannot run is otherwise found only after the paid attempt, and is
    then counted as a failure the agent can fix, so the task spends every attempt it is allowed.
    """
    if backend == "wsl":
        if image != DEFAULT_IMAGE:
            raise IsolationUnavailable("a Docker check image cannot be used with WSL checks")
        from core.verified_runs.wsl_checks import run_isolated_wsl

        with tempfile.TemporaryDirectory(prefix="studio-wsl-preflight-") as temp:
            result = run_isolated_wsl(
                Path(temp),
                ("python", "-c", "import pytest, hypothesis"),
                distro=wsl_distro,
                timeout_s=30,
            )
        if result.timed_out or result.exit_code != 0:
            raise IsolationUnavailable(
                "WSL check runtime cannot import pytest and Hypothesis inside the boundary"
            )
        if source is not None:
            collection_signals, observe_collection = _watch_missing_check_output()
            collected = run_isolated_wsl(
                source,
                ("python", "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"),
                distro=wsl_distro,
                timeout_s=60,
                output_observer=observe_collection,
            )
            if collected.timed_out or collected.exit_code in {3, 4}:
                raise IsolationUnavailable(
                    "WSL project test collection failed before the provider starts"
                )
            if collected.exit_code not in {0, 5} and (
                "dependency" in collection_signals
                or _MISSING_TEST_DEPENDENCY.search(collected.output_tail)
            ):
                raise IsolationUnavailable(
                    "WSL project tests need a missing Linux dependency before the provider starts"
                )
            for argv, timeout_s in checks:
                signals, observe_selected = _watch_missing_check_output()
                baseline = run_isolated_wsl(
                    source,
                    argv,
                    distro=wsl_distro,
                    timeout_s=timeout_s,
                    max_output=16000,
                    output_observer=observe_selected,
                )
                if baseline.timed_out or baseline.exit_code is None:
                    raise IsolationUnavailable(
                        "WSL selected check did not finish before the provider starts"
                    )
                if "command" in signals or _MISSING_CHECK_COMMAND.search(baseline.output_tail):
                    raise IsolationUnavailable(
                        "WSL selected check command is unavailable before the provider starts"
                    )
                if "dependency" in signals or _MISSING_TEST_DEPENDENCY.search(baseline.output_tail):
                    raise IsolationUnavailable(
                        "WSL selected check needs a missing Linux dependency before the provider starts"
                    )
        return
    if backend != "docker":
        raise IsolationUnavailable(f"unsupported check backend: {backend}")
    if not image or image.startswith("-") or any(c.isspace() for c in image):
        raise IsolationUnavailable("invalid verification image")
    _ensure_image(image)


def run_isolated(
    source: Path,
    argv: Sequence[str],
    *,
    image: str = DEFAULT_IMAGE,
    timeout_s: float = 300,
    extra_files: Mapping[Path, str] | None = None,
    max_output: int = 4000,
    backend: str = "docker",
    wsl_distro: str = "Ubuntu",
) -> IsolatedRun:
    """Copy a snapshot into a no-network, read-only, non-root container and run a check.

    ``extra_files`` maps owner-generated tests to absolute container paths. Only the
    harness should supply it. Source files are copied, never bind mounted.
    """
    if backend == "wsl":
        if image != DEFAULT_IMAGE:
            raise IsolationUnavailable("a Docker check image cannot be used with WSL checks")
        from core.verified_runs.wsl_checks import run_isolated_wsl

        return run_isolated_wsl(
            source,
            argv,
            distro=wsl_distro,
            timeout_s=timeout_s,
            extra_files=extra_files,
            max_output=max_output,
        )
    if backend != "docker":
        raise IsolationUnavailable(f"unsupported check isolation backend: {backend}")
    if not source.is_dir():
        raise IsolationUnavailable(f"check source is not a directory: {source}")
    if not image or image.startswith("-") or any(c.isspace() for c in image):
        raise IsolationUnavailable("invalid verification image")
    _ensure_image(image)
    command = _container_argv(argv)
    started = time.monotonic()
    container = ""
    staging = ""
    snapshot_image = ""
    snapshot_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        snapshot_dir = tempfile.TemporaryDirectory(prefix="studio-check-snapshot-")
        snapshot = Path(snapshot_dir.name) / "workspace"
        links = links_in(source)
        if links:
            raise IsolationUnavailable(f"verification source contains a link: {links[0]}")
        shutil.copytree(
            source,
            snapshot,
            ignore=shutil.ignore_patterns(
                ".git", "__pycache__", ".pytest_cache", ".hypothesis", ".dream-studio"
            ),
        )
        prepared = _docker("create", "--workdir", "/workspace", image, "true", timeout=60)
        staging = prepared.stdout.strip()
        if not _CONTAINER_ID.fullmatch(staging):
            raise IsolationUnavailable("Docker returned an invalid staging identifier")
        _docker("cp", str(snapshot) + "/.", f"{staging}:/workspace", timeout=120)
        for host, target in (extra_files or {}).items():
            if (
                not host.is_file()
                or not target.startswith("/workspace/")
                or ".." in Path(target).parts
            ):
                raise IsolationUnavailable(
                    "an extra verification file has an invalid source or target"
                )
            _docker("cp", str(host), f"{staging}:{target}", timeout=30)
        snapshot_image = _docker("commit", staging, timeout=120).stdout.strip()
        if not _IMAGE_ID.fullmatch(snapshot_image):
            raise IsolationUnavailable("Docker returned an invalid snapshot image identifier")
        _docker("rm", "--force", staging)
        staging = ""
        created = _docker(
            "create",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "128",
            "--memory",
            "1g",
            "--cpus",
            "2",
            "--user",
            "65534:65534",
            "--workdir",
            "/workspace",
            "--env",
            "HOME=/tmp",
            "--env",
            "PYTHONPATH=/workspace",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=64m",
            snapshot_image,
            *command,
            timeout=60,
        )
        container = created.stdout.strip()
        if not _CONTAINER_ID.fullmatch(container):
            raise IsolationUnavailable("Docker returned an invalid container identifier")
        configured = _docker("inspect", "--format", "{{json .}}", container)
        try:
            details = json.loads(configured.stdout)
            host = details["HostConfig"]
            secure = (
                host["NetworkMode"] == "none"
                and host["ReadonlyRootfs"] is True
                and not host.get("Binds")
                and not host.get("Mounts")
                and "ALL" in host.get("CapDrop", [])
                and "no-new-privileges" in host.get("SecurityOpt", [])
                and details["Config"]["User"] == "65534:65534"
            )
        except (KeyError, TypeError, ValueError):
            secure = False
        if not secure:
            raise IsolationUnavailable("Docker did not apply the required check boundary")
        ran: BoundedRun = run_bounded(
            ["docker", "start", "--attach", container],
            source,
            {"PATH": os.environ.get("PATH", "")},
            timeout_s,
            max_output=max_output,
        )
        if ran.timed_out:
            return IsolatedRun(
                None, True, ran.output_tail, ran.output_chars, round(time.monotonic() - started, 3)
            )
        inspected = _docker("inspect", "--format", "{{.State.ExitCode}}", container)
        try:
            exit_code = int(inspected.stdout.strip())
        except ValueError as exc:
            raise IsolationUnavailable("Docker did not report the check exit code") from exc
        return IsolatedRun(
            exit_code,
            False,
            ran.output_tail,
            ran.output_chars,
            round(time.monotonic() - started, 3),
        )
    except OSError as exc:
        raise IsolationUnavailable(f"the isolated check could not start: {exc}") from exc
    finally:
        for candidate in (container, staging):
            if not candidate or not _CONTAINER_ID.fullmatch(candidate):
                continue
            try:
                removed = subprocess.run(
                    ["docker", "rm", "--force", candidate], capture_output=True, timeout=30
                )
                if removed.returncode:
                    _LOG.warning("Docker container cleanup failed for %s", candidate)
            except (OSError, subprocess.SubprocessError) as exc:
                _LOG.warning("Docker container cleanup failed for %s: %s", candidate, exc)
        if snapshot_image and _IMAGE_ID.fullmatch(snapshot_image):
            try:
                removed = subprocess.run(
                    ["docker", "image", "rm", snapshot_image], capture_output=True, timeout=30
                )
                if removed.returncode:
                    _LOG.warning("Docker image cleanup failed for %s", snapshot_image)
            except (OSError, subprocess.SubprocessError) as exc:
                _LOG.warning("Docker image cleanup failed for %s: %s", snapshot_image, exc)
        if snapshot_dir is not None:
            snapshot_dir.cleanup()
