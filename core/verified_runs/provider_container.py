"""Run a provider process in a disposable Docker filesystem with no host mounts.

The Docker daemon and image are trusted prerequisites. Provider output is treated as
untrusted archive content and is validated before it reaches the run clone.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Mapping, Sequence

from core.verified_runs.egress import verify_boundary
from core.verified_runs.protected_checks import IsolationUnavailable, _docker
from core.verified_runs.providers.base import _is_device_name

PINNED_CLAUDE_VERSION = "2.1.331"
DEFAULT_PROVIDER_IMAGE = f"dream-studio/claude-provider:{PINNED_CLAUDE_VERSION}"
_RECIPE_LABEL = "org.dream-studio.provider-recipe-sha256"
_ID = re.compile(r"^[a-f0-9]{12,64}$")
_IMAGE_ID = re.compile(r"^sha256:[a-f0-9]{64}$")
_LOG = logging.getLogger(__name__)
_EXCLUDED = frozenset(
    {".git", ".claude", ".dream-studio", "__pycache__", ".pytest_cache", ".hypothesis"}
)
_MAX_ARCHIVE = 128 * 1024 * 1024


def _resolve_image_id(image: str) -> str:
    """Return the immutable ``sha256:`` ID the tag points at right now.

    A tag can be moved at any time. Everything that runs afterwards must be addressed by this ID so
    a retag between validation and use cannot change what executes.
    """
    image_id = _docker("image", "inspect", "--format", "{{.Id}}", image).stdout.strip()
    if not _IMAGE_ID.fullmatch(image_id):
        raise IsolationUnavailable("Docker returned an invalid provider image identifier")
    return image_id


def _check_claude_version(image_id: str) -> None:
    """Fail closed unless the image really contains the pinned Claude Code, whatever its labels say."""
    try:
        reported = _docker(
            "run",
            "--rm",
            "--network",
            "none",
            "--log-driver",
            "none",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "65534:65534",
            image_id,
            "claude",
            "--version",
            timeout=120,
        ).stdout.split()
    except IsolationUnavailable as exc:
        raise IsolationUnavailable(f"provider image version could not be checked: {exc}") from exc
    if not reported or reported[0] != PINNED_CLAUDE_VERSION:
        raise IsolationUnavailable(
            f"provider image reports Claude Code {' '.join(reported) or 'nothing'}, "
            f"not the pinned {PINNED_CLAUDE_VERSION}"
        )


def ensure_provider_image(image: str) -> str:
    """Validate the provider image and return its immutable ID, the only handle to run from."""
    if not image or image.startswith("-") or any(c.isspace() for c in image):
        raise IsolationUnavailable("invalid provider image")
    if image != DEFAULT_PROVIDER_IMAGE:
        return _resolve_image_id(image)
    try:
        dockerfile = Path(__file__).with_name("Dockerfile.provider").read_text(encoding="utf-8")
    except OSError as exc:
        raise IsolationUnavailable(f"provider image recipe could not be read: {exc}") from exc
    recipe_hash = hashlib.sha256(dockerfile.encode("utf-8")).hexdigest()
    reusable = False
    try:
        details = _docker("image", "inspect", "--format", "{{json .Config.Labels}}", image).stdout
        labels = json.loads(details)
        reusable = isinstance(labels, dict) and labels.get(_RECIPE_LABEL) == recipe_hash
    except (IsolationUnavailable, TypeError, ValueError) as exc:
        _LOG.info(
            "provider image %s has no usable recipe label (%s); rebuilding from the shipped recipe",
            image,
            exc,
        )
    if not reusable:
        try:
            built = subprocess.run(
                ["docker", "build", "--label", f"{_RECIPE_LABEL}={recipe_hash}", "-t", image, "-"],
                input=dockerfile,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=900,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise IsolationUnavailable(f"provider image build failed: {exc}") from exc
        if built.returncode:
            raise IsolationUnavailable(
                "provider image build failed: " + (built.stderr or built.stdout)[-500:]
            )
    # The label is only a claim any local image can carry; the version is checked in the image itself.
    image_id = _resolve_image_id(image)
    _check_claude_version(image_id)
    return image_id


def _snapshot(source: Path, target: Path) -> None:
    if not source.is_dir():
        raise IsolationUnavailable(f"provider workspace is not a directory: {source}")
    target.mkdir()
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        if any(part.lower() in _EXCLUDED for part in relative.parts):
            continue
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise IsolationUnavailable(f"provider workspace contains a link: {relative}")
        destination = target / relative
        if path.is_dir():
            destination.mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            if not stat.S_ISREG(path.stat().st_mode):
                raise IsolationUnavailable(
                    f"provider workspace contains a special file: {relative}"
                )
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
        else:
            raise IsolationUnavailable(f"provider workspace contains a special file: {relative}")


def _inspect_boundary(container: str, network: str = "bridge") -> None:
    try:
        details = json.loads(_docker("inspect", "--format", "{{json .}}", container).stdout)
        host = details["HostConfig"]
        config = details["Config"]
        secure = (
            host["ReadonlyRootfs"]
            is False  # the provider must edit its private container filesystem
            and not host.get("Binds")
            and not host.get("Mounts")
            and not details.get("Mounts")
            and "ALL" in host.get("CapDrop", [])
            and "no-new-privileges" in host.get("SecurityOpt", [])
            and config["User"] == "65534:65534"
            and host["NetworkMode"] == network
            and not host.get("Privileged")
            and (host.get("LogConfig") or {}).get("Type") == "none"
        )
    except (KeyError, TypeError, ValueError):
        secure = False
    if not secure:
        raise IsolationUnavailable("Docker did not apply the provider boundary")
    if network != "bridge":
        verify_boundary(
            container, network
        )  # an egress network: internal, and the provider on no other


def _read_output(container: str, destination: Path) -> None:
    try:
        proc = subprocess.Popen(
            ["docker", "cp", f"{container}:/workspace/.", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise IsolationUnavailable(f"provider output could not be read: {exc}") from exc
    expired = False

    def stop_on_timeout() -> None:
        nonlocal expired
        if proc.poll() is None:
            expired = True
            try:
                proc.kill()
            except OSError as exc:
                _LOG.warning("provider archive reader could not be stopped: %s", exc)

    timer = threading.Timer(120, stop_on_timeout)
    timer.start()
    chunks: list[bytes] = []
    length = 0
    oversized = False
    try:
        assert proc.stdout is not None
        while chunk := proc.stdout.read(65536):
            length += len(chunk)
            if length > _MAX_ARCHIVE:
                oversized = True
                proc.kill()
                break
            chunks.append(chunk)
        proc.wait()
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()
    if expired or oversized or proc.returncode:
        raise IsolationUnavailable("provider output archive failed or exceeded the size limit")
    destination.mkdir()
    total = 0
    try:
        import io

        with tarfile.open(fileobj=io.BytesIO(b"".join(chunks)), mode="r:") as archive:
            for member in archive:
                name = PurePosixPath(member.name)
                parts = tuple(part for part in name.parts if part not in ("", "."))
                if not parts:
                    continue
                if (
                    name.is_absolute()
                    or ".." in parts
                    or any(p.lower() in _EXCLUDED for p in parts)
                ):
                    raise IsolationUnavailable(
                        f"provider output has a forbidden path: {member.name}"
                    )
                if any(
                    ":" in p
                    or "\\" in p
                    or p.rstrip(". ") != p
                    or (os.name == "nt" and _is_device_name(p))
                    for p in parts
                ):
                    raise IsolationUnavailable(
                        f"provider output has an unsafe filename: {member.name}"
                    )
                target = destination.joinpath(*parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    total += member.size
                    if total > _MAX_ARCHIVE:
                        raise IsolationUnavailable("provider output exceeded the size limit")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise IsolationUnavailable("provider output contained an unreadable file")
                    with target.open("wb") as out:
                        shutil.copyfileobj(stream, out)
                    target.chmod(0o755 if member.mode & 0o111 else 0o644)
                else:
                    raise IsolationUnavailable(
                        f"provider output contains a link or special file: {member.name}"
                    )
    except (OSError, tarfile.TarError, UnicodeError, ValueError) as exc:
        raise IsolationUnavailable(f"provider output is not a safe archive: {exc}") from exc


def _lands_in_excluded(root: Path, target: Path) -> bool:
    """True when the file system takes ``target`` to a protected name under ``root``, or out of it.

    Names are matched literally when the archive is read, but a file system can give a folder a second name: on
    Windows ``GIT~1`` is ``.git`` once ``.git`` exists. Asking the file system where the path really goes, before
    anything is written, is what catches every such name and not only the ones listed.
    """
    try:
        parts = Path(os.path.realpath(target)).relative_to(root).parts
    except ValueError:
        return True
    return any(part.lower() in _EXCLUDED for part in parts)


def _import_output(source: Path, destination: Path) -> None:
    # Validation and extraction have finished before touching the run clone. The
    # clone's .git and provider settings are never imported from the container.
    root = Path(os.path.realpath(destination))
    for path in source.rglob("*"):
        if _lands_in_excluded(root, destination / path.relative_to(source)):
            raise IsolationUnavailable(
                f"provider output would write to protected run state: {path.relative_to(source)}"
            )
    for path in destination.rglob("*"):
        relative = path.relative_to(destination)
        if any(part.lower() in _EXCLUDED for part in relative.parts):
            continue
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise IsolationUnavailable(f"run workspace contains a link: {relative}")
    for path in sorted(destination.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        relative = path.relative_to(destination)
        if any(part.lower() in _EXCLUDED for part in relative.parts):
            continue
        counterpart = source / relative
        if path.is_dir():
            if not counterpart.is_dir():
                path.rmdir()
        elif not counterpart.is_file():
            path.unlink()
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        counterpart = destination / relative
        if path.is_dir():
            counterpart.mkdir(parents=True, exist_ok=True)
        else:
            counterpart.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, counterpart)
            shutil.copymode(path, counterpart)


@dataclass
class ProviderContainer:
    workspace: Path
    image: str
    command: Sequence[str]
    env: Mapping[str, str]
    container: str = ""
    staging: str = ""
    snapshot_image: str = ""
    process: subprocess.Popen[str] | None = None
    #: "bridge" reaches whatever the host reaches; an egress run names the internal network its sidecar is on.
    network: str = "bridge"

    def start(self) -> subprocess.Popen[str]:
        image_id = ensure_provider_image(self.image)
        with tempfile.TemporaryDirectory(prefix="studio-provider-snapshot-") as temp:
            snapshot = Path(temp) / "workspace"
            _snapshot(self.workspace, snapshot)
            try:
                self.staging = _docker(
                    "create",
                    "--log-driver",
                    "none",
                    "--workdir",
                    "/workspace",
                    image_id,
                    "sh",
                    "-c",
                    "chown -R 65534:65534 /workspace",
                ).stdout.strip()
                if not _ID.fullmatch(self.staging):
                    raise IsolationUnavailable("Docker returned an invalid staging identifier")
                _docker("cp", str(snapshot) + "/.", f"{self.staging}:/workspace", timeout=120)
                _docker("start", "--attach", self.staging, timeout=120)
                self.snapshot_image = _docker("commit", self.staging, timeout=120).stdout.strip()
                if not _IMAGE_ID.fullmatch(self.snapshot_image):
                    raise IsolationUnavailable(
                        "Docker returned an invalid snapshot image identifier"
                    )
            finally:
                if self.staging and _ID.fullmatch(self.staging):
                    _docker("rm", "--force", self.staging)
                    self.staging = ""
        args = [
            "create",
            "--log-driver",
            "none",
            "--interactive",
            "--network",
            self.network,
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
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=64m",
        ]
        for key, value in self.env.items():
            args.extend(("--env", f"{key}={value}"))
        self.container = _docker(
            *args, self.snapshot_image, *self.command, timeout=60
        ).stdout.strip()
        if not _ID.fullmatch(self.container):
            raise IsolationUnavailable("Docker returned an invalid provider identifier")
        _inspect_boundary(self.container, self.network)
        try:
            self.process = subprocess.Popen(
                ["docker", "start", "--attach", "--interactive", self.container],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            raise IsolationUnavailable(f"could not attach to provider container: {exc}") from exc
        return self.process

    def finish(self, *, import_files: bool) -> None:
        cleanup_failures: list[str] = []
        try:
            if import_files and self.container and _ID.fullmatch(self.container):
                try:
                    details = json.loads(
                        _docker("inspect", "--format", "{{json .State}}", self.container).stdout
                    )
                except (TypeError, ValueError) as exc:
                    raise IsolationUnavailable("Docker did not report provider state") from exc
                if details.get("Running") or details.get("ExitCode") != 0:
                    raise IsolationUnavailable("provider container did not exit successfully")
                with tempfile.TemporaryDirectory(prefix="studio-provider-output-") as temp:
                    output = Path(temp) / "workspace"
                    _read_output(self.container, output)
                    try:
                        _import_output(output, self.workspace)
                    except (OSError, UnicodeError, ValueError) as exc:
                        raise IsolationUnavailable(
                            f"provider output could not be imported: {exc}"
                        ) from exc
        finally:
            for field in ("container", "staging"):
                ident = getattr(self, field)
                if ident and _ID.fullmatch(ident):
                    try:
                        _docker("rm", "--force", ident)
                    except IsolationUnavailable as exc:
                        _LOG.warning("provider container cleanup failed: %s", exc)
                        cleanup_failures.append(field)
                    else:
                        setattr(self, field, "")
            if self.snapshot_image and _IMAGE_ID.fullmatch(self.snapshot_image):
                try:
                    _docker("image", "rm", self.snapshot_image)
                except IsolationUnavailable as exc:
                    _LOG.warning("provider image cleanup failed: %s", exc)
                    cleanup_failures.append("snapshot_image")
                else:
                    self.snapshot_image = ""
            if cleanup_failures:
                raise IsolationUnavailable(
                    "provider cleanup could not be confirmed: " + ", ".join(cleanup_failures)
                )
