"""Run a Linux provider in WSL bubblewrap with only a staged workspace mounted.

The Windows checkout and Studio authority are never mounted in the sandbox. The
operator's WSL distro and bubblewrap installation are trusted prerequisites.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from core.verified_runs.protected_checks import IsolationUnavailable
from core.verified_runs.provider_container import _EXCLUDED, _import_output, _snapshot
from core.verified_runs.providers.base import PROVIDER_ENV, _is_device_name
from core.verified_runs.wsl_boundary import BOUNDARY_PROBE

_DISTRO = re.compile(r"^[A-Za-z0-9._-]+$")
_MAX_FILES = 20_000
_MAX_OUTPUT_BYTES = 128 * 1024 * 1024
_DEDICATED_CLI_ROOT = "/opt/dream-studio-provider"
_ENV_ALLOWED = frozenset({"LANG", "LC_ALL", "TERM"})
_SECRET_ENV_ALLOWED = frozenset(
    {
        PROVIDER_ENV,
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "NODE_EXTRA_CA_CERTS",
    }
)
_EXEC_WITH_ENV = (
    "import json,os,sys; "
    "values=json.load(open('/run/secrets/provider.json', encoding='utf-8')); "
    "os.environ.update(values); os.execvp(sys.argv[1], sys.argv[1:])"
)


def _wsl(distro: str, *args: str) -> list[str]:
    if os.name != "nt":
        raise IsolationUnavailable("WSL provider isolation requires a Windows host")
    if not _DISTRO.fullmatch(distro):
        raise IsolationUnavailable("invalid WSL distro name")
    system_root = Path(os.environ.get("SystemRoot") or "C:/Windows")
    executable = system_root / "System32" / "wsl.exe"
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
    translated = result.stdout.strip()
    if result.returncode or not translated.startswith("/mnt/") or "\n" in translated:
        raise IsolationUnavailable("WSL could not translate the staged workspace")
    return translated


def _installed_cli_root(distro: str) -> str | None:
    """Mount only the dedicated package directory when the distro has one."""
    try:
        result = subprocess.run(
            _wsl(distro, "/usr/bin/test", "-d", _DEDICATED_CLI_ROOT + "/bin"),
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise IsolationUnavailable(
            f"WSL provider installation could not be inspected: {exc}"
        ) from exc
    return _DEDICATED_CLI_ROOT if result.returncode == 0 else None


def _sandbox_prefix(
    stage: str,
    env: Mapping[str, str],
    secret_path: str | None = None,
    cli_root: str | None = None,
) -> list[str]:
    unexpected = sorted(set(env) - _ENV_ALLOWED)
    if unexpected:
        raise IsolationUnavailable(
            "WSL sandbox does not accept provider environment values: " + ", ".join(unexpected)
        )
    args = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--share-net",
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
        "/etc/resolv.conf",
        "/etc/resolv.conf",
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
        "--bind",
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
        "/opt/dream-studio-provider/bin:/usr/local/bin:/usr/bin:/bin",
    ]
    if cli_root is not None:
        if cli_root != _DEDICATED_CLI_ROOT:
            raise IsolationUnavailable("invalid WSL provider installation root")
        args.extend(("--dir", "/opt", "--ro-bind", cli_root, cli_root))
    if secret_path is not None:
        args.extend(
            (
                "--dir",
                "/run",
                "--dir",
                "/run/secrets",
                "--ro-bind",
                secret_path,
                "/run/secrets/provider.json",
            )
        )
    for key in sorted(env):
        args.extend(("--setenv", key, env[key]))
    return args


def _sandbox_args(
    stage: str,
    command: Sequence[str],
    env: Mapping[str, str],
    secret_path: str | None = None,
    cli_root: str | None = None,
) -> list[str]:
    if not command or not all(isinstance(item, str) and item for item in command):
        raise IsolationUnavailable("provider command is empty or invalid")
    try:
        for item in command:
            item.encode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise IsolationUnavailable("provider command is not valid UTF-8") from exc
    executable = (
        ["/usr/bin/python3", "-c", _EXEC_WITH_ENV, *command]
        if secret_path is not None
        else list(command)
    )
    return [*_sandbox_prefix(stage, env, secret_path, cli_root), "--", *executable]


def _validate_output(stage: Path) -> None:
    entries = 0
    files = 0
    size = 0
    for path in stage.rglob("*"):
        entries += 1
        if entries > _MAX_FILES:
            raise IsolationUnavailable("provider output exceeded entry limit")
        relative = path.relative_to(stage)
        if any(
            part.lower() in _EXCLUDED
            or part.rstrip(" .") != part
            or ":" in part
            or _is_device_name(part)
            for part in relative.parts
        ):
            raise IsolationUnavailable(f"provider output has a forbidden path: {relative}")
        try:
            mode = path.lstat().st_mode
        except OSError as exc:
            raise IsolationUnavailable(f"provider output could not be inspected: {exc}") from exc
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise IsolationUnavailable(
                f"provider output contains a link or special file: {relative}"
            )
        files += 1
        try:
            size += path.stat().st_size
        except OSError as exc:
            raise IsolationUnavailable(f"provider output could not be inspected: {exc}") from exc
        if files > _MAX_FILES or size > _MAX_OUTPUT_BYTES:
            raise IsolationUnavailable("provider output exceeded file or size limit")


def _cleanup_stage(temp: tempfile.TemporaryDirectory[str]) -> None:
    target = Path(temp.name).resolve()
    temp_root = Path(tempfile.gettempdir()).resolve()
    if target.parent != temp_root or not target.name.startswith("studio-wsl-provider-"):
        raise IsolationUnavailable("WSL provider staging path is outside the expected temp root")
    try:
        temp.cleanup()
    except OSError as exc:
        if os.name != "nt":
            raise IsolationUnavailable(f"WSL provider staging cleanup failed: {exc}") from exc
        # DrvFs can create names ending in dots or spaces that Win32's normal
        # path conversion cannot delete. The extended path names them exactly.
        try:
            shutil.rmtree("\\\\?\\" + str(target))
        except OSError as retry_exc:
            raise IsolationUnavailable(
                f"WSL provider staging cleanup failed; retry removal at {target}: {retry_exc}"
            ) from retry_exc


@dataclass
class WslProviderSandbox:
    workspace: Path
    command: Sequence[str]
    env: Mapping[str, str] = field(default_factory=dict)
    distro: str = "Ubuntu"
    process: subprocess.Popen[str] | None = None
    _temp: tempfile.TemporaryDirectory[str] | None = None
    _stage: Path | None = None
    _secret: Path | None = None

    def start(self) -> subprocess.Popen[str]:
        if self.process is not None:
            raise IsolationUnavailable("WSL provider was already started")
        unexpected = sorted(set(self.env) - _SECRET_ENV_ALLOWED - _ENV_ALLOWED)
        if unexpected or not all(isinstance(value, str) for value in self.env.values()):
            raise IsolationUnavailable("WSL provider environment has unsupported values")
        self._temp = tempfile.TemporaryDirectory(prefix="studio-wsl-provider-")
        self._stage = Path(self._temp.name) / "workspace"
        try:
            _snapshot(self.workspace, self._stage)
            stage_linux = _linux_path(self.distro, self._stage)
            cli_root = _installed_cli_root(self.distro)
            base = _sandbox_prefix(stage_linux, {}, cli_root=cli_root)
            # Reject host drive aliases under recursively mounted Linux system paths.
            probe = subprocess.run(
                _wsl(
                    self.distro,
                    *base,
                    "--",
                    "/usr/bin/python3",
                    "-c",
                    BOUNDARY_PROBE,
                ),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            if probe.returncode:
                raise IsolationUnavailable("WSL bubblewrap did not prove the host mount is hidden")
            secret_linux: str | None = None
            secret_values = {
                key: value for key, value in self.env.items() if key in _SECRET_ENV_ALLOWED
            }
            benign_values = {key: value for key, value in self.env.items() if key in _ENV_ALLOWED}
            if secret_values:
                secret = Path(self._temp.name) / "provider-env.json"
                self._secret = secret
                secret.write_text(json.dumps(secret_values), encoding="utf-8")
                secret_linux = _linux_path(self.distro, secret)
            self.process = subprocess.Popen(
                _wsl(
                    self.distro,
                    *_sandbox_args(
                        stage_linux, self.command, benign_values, secret_linux, cli_root
                    ),
                ),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            return self.process
        except (
            OSError,
            UnicodeError,
            ValueError,
            subprocess.SubprocessError,
            IsolationUnavailable,
        ) as exc:
            self.finish(import_files=False)
            if isinstance(exc, IsolationUnavailable):
                raise
            raise IsolationUnavailable(f"WSL provider could not start: {exc}") from exc

    def finish(self, *, import_files: bool) -> None:
        try:
            if import_files:
                if self.process is None or self.process.poll() is None or self.process.returncode:
                    raise IsolationUnavailable("WSL provider did not exit successfully")
                if self._stage is None:
                    raise IsolationUnavailable("WSL provider staging directory is missing")
                _validate_output(self._stage)
                try:
                    _import_output(self._stage, self.workspace)
                except (OSError, UnicodeError, ValueError) as exc:
                    raise IsolationUnavailable(
                        f"provider output could not be imported: {exc}"
                    ) from exc
        finally:
            cleanup_error: IsolationUnavailable | None = None
            if self._secret is not None:
                try:
                    self._secret.unlink(missing_ok=True)
                except OSError as exc:
                    cleanup_error = IsolationUnavailable(
                        f"WSL provider credential file could not be removed: {self._secret}: {exc}"
                    )
                else:
                    self._secret = None
            if self._temp is not None:
                try:
                    _cleanup_stage(self._temp)
                except IsolationUnavailable as exc:
                    cleanup_error = cleanup_error or exc
                else:
                    self._temp = None
                    self._stage = None
            if cleanup_error is not None:
                raise cleanup_error
