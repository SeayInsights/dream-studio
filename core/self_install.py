"""`ds self-install`: install Dream Studio into its home as a versioned app.

Before this, every surface -- the `ds` launcher, every Claude Code hook, the MCP
server -- ran code straight out of a git checkout. A branch switch, a dirty
working tree or a half-finished edit in that checkout changed what the live hooks
executed, and the migration-activation state was written back into the tree.

Layout under the home (H):

    H/app/<version>-<sha10>/venv/       one venv per built commit, never edited
    H/app/<version>-<sha10>/app.json    what was built: version, sha, ref, source repo
    H/app/current                       junction (Windows) or symlink to the live app
    H/app/previous                      text: the app id `current` replaced (rollback)
    H/state/installed-version           "<version> <full sha>"
    H/bin/ds.cmd (H/bin/ds elsewhere)   the ONE launcher: ds-rs first, then current app's ds --home H
    H/bin/ds-rs(.exe)                   the Rust binary the launcher tries first (see below)

The order is what makes it safe. Everything that can fail runs BEFORE anything the
running system reads is touched: the wheel is built from `git archive <ref>` (never
the working tree), installed into a fresh venv, smoke-tested, the authority is
backed up with VACUUM INTO and migrated by the NEW app. Only then does `current`
move. A failure anywhere before that leaves the previous app, launcher and
installed-version exactly as they were. Hooks spell the interpreter through
H/app/current, so a switch or a rollback moves them too.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.config.paths import APP_HOME_MARKER

IS_WINDOWS = platform.system() == "Windows"
APP_DIRNAME = "app"
CURRENT = "current"
PREVIOUS = "previous"
APP_RECORD = "app.json"
#: <version>-<sha10>: what app/previous may name. Anything else (a path, "..") is refused.
APP_ID = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_]*-[0-9a-f]{10}")


class SelfInstallError(RuntimeError):
    """A self-install or rollback step failed; nothing was switched."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise SelfInstallError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")


def venv_ds(venv: Path) -> Path:
    return venv / ("Scripts/ds.exe" if IS_WINDOWS else "bin/ds")


def launcher_path(home: Path) -> Path:
    return home / "bin" / ("ds.cmd" if IS_WINDOWS else "ds")


def ds_rs_name() -> str:
    return "ds-rs.exe" if IS_WINDOWS else "ds-rs"


def ds_rs_path(home: Path) -> Path:
    """Where self-install puts the Rust binary the launchers try first."""
    return home / "bin" / ds_rs_name()


#: What `ds-rs ds ARGS` exits with, before it has read stdin, written a file or printed a byte,
#: when only Python can answer; and the code of a binary too old to know the `ds` subcommand.
#: Both mean "Rust did not run this": the launcher runs Python. The same two codes as
#: `FALLBACK_CODES` in interfaces/cli/ds_route.py (a test holds them equal).
RS_NOT_ROUTED = 78
RS_TOO_OLD = 2

#: `DS_FORCE_PYTHON` values that turn the Rust attempt off, as ds_route.py reads them.
FORCE_PYTHON_VALUES = ("1", "true", "yes", "on")


def launcher_content(home: Path) -> str:
    """The launcher in <home>/bin: try ds-rs first, else the current app's ds.

    `ds-rs ds ARGS` answers the few commands Rust has (`rust/CUTOVER.md`) with Python's exact
    output, and exits 78 (or 2, a binary too old to know `ds`) before it has read standard
    input or printed anything for everything else; the launcher then runs Python with the
    same arguments and the same, untouched, stdin. Asking Rust first costs an unrouted
    command one short process start and saves a routed one the Python start-up.
    DS_FORCE_PYTHON turns the attempt off; DS_RS_BIN names another binary.
    """
    ds = venv_ds(home / APP_DIRNAME / CURRENT / "venv")
    rs = ds_rs_path(home)
    if IS_WINDOWS:
        force = "".join(
            f'if /i "%DS_FORCE_PYTHON%"=="{v}" goto python\r\n' for v in FORCE_PYTHON_VALUES
        )
        return (
            "@echo off\r\n"
            "setlocal\r\n"
            f"{force}"
            'set "DS_RS=%DS_RS_BIN%"\r\n'
            f'if not defined DS_RS set "DS_RS={rs}"\r\n'
            'if not exist "%DS_RS%" goto python\r\n'
            f'"%DS_RS%" ds --home "{home}" %*\r\n'
            f"if %ERRORLEVEL% EQU {RS_NOT_ROUTED} goto python\r\n"
            f"if %ERRORLEVEL% EQU {RS_TOO_OLD} goto python\r\n"
            "exit /b %ERRORLEVEL%\r\n"
            ":python\r\n"
            f'"{ds}" --home "{home}" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
        )
    forced = "|".join(
        "".join(f"[{c.upper()}{c}]" if c.isalpha() else c for c in v) for v in FORCE_PYTHON_VALUES
    )
    return (
        "#!/bin/sh\n"
        f'rs="${{DS_RS_BIN:-{rs}}}"\n'
        'case "${DS_FORCE_PYTHON:-}" in\n'
        f"  {forced}) ;;\n"
        "  *)\n"
        '    if [ -f "$rs" ] && [ -x "$rs" ]; then\n'
        f'      "$rs" ds --home "{home}" "$@"\n'
        "      rc=$?\n"
        f'      if [ "$rc" -ne {RS_NOT_ROUTED} ] && [ "$rc" -ne {RS_TOO_OLD} ]; then exit "$rc"; fi\n'
        "    fi\n"
        "    ;;\n"
        "esac\n"
        f'exec "{ds}" --home "{home}" "$@"\n'
    )


def _ps_quote(text: str) -> str:
    """*text* as a PowerShell single-quoted literal (nothing in it is interpolated)."""
    return "'" + text.replace("'", "''") + "'"


def _powershell_launcher(home: Path) -> str:
    """The ds.ps1 launcher: ds-rs first, then the installed ds.exe itself, never through cmd.exe.

    Going ds.ps1 -> ds.cmd -> ds.exe hands the arguments to cmd.exe, which ends the
    command line at the first newline (a multi-line --content arrived as its first
    line), and a script does not forward its own pipeline input to the native command it
    calls (piped stdin arrived empty). Both were then stored as if they were the whole
    input. Calling ds.exe directly keeps every argument; stdin is forwarded explicitly,
    as UTF-8 because Windows PowerShell 5.1 would otherwise pipe it as ASCII.

    ds-rs is tried even when input is piped in (PowerShell says input is expected whenever
    stdin is redirected, which is every hook and CI call): it is not given the pipeline, no
    command it answers reads standard input, and a declined call has consumed none of it, so
    the Python leg below still gets all of it.
    """
    ds = _ps_quote(str(venv_ds(home / APP_DIRNAME / CURRENT / "venv")))
    h = _ps_quote(str(home))
    rs = _ps_quote(str(ds_rs_path(home)))
    force = ", ".join(_ps_quote(v) for v in FORCE_PYTHON_VALUES)
    return (
        "$OutputEncoding = [System.Text.UTF8Encoding]::new($false)\r\n"
        f"$rs = if ($env:DS_RS_BIN) {{ $env:DS_RS_BIN }} else {{ {rs} }}\r\n"
        f'$forced = @({force}) -contains "$env:DS_FORCE_PYTHON".Trim().ToLowerInvariant()\r\n'
        "if (-not $forced -and (Test-Path -LiteralPath $rs -PathType Leaf)) {\r\n"
        "    try { & $rs ds --home "
        + h
        + " @args; $code = $LASTEXITCODE } catch { $code = "
        + str(RS_NOT_ROUTED)
        + " }\r\n"
        f"    if ($code -ne {RS_NOT_ROUTED} -and $code -ne {RS_TOO_OLD}) {{ exit $code }}\r\n"
        "}\r\n"
        f"if ($MyInvocation.ExpectingInput) {{ $input | & {ds} --home {h} @args }}"
        f" else {{ & {ds} --home {h} @args }}\r\n"
        "exit $LASTEXITCODE\r\n"
    )


def delegating_launchers(home: Path) -> dict[str, str]:
    """Launchers that run <home>'s current app: a launcher elsewhere on PATH must never
    pin a checkout or one app version.

    ds.cmd (and the POSIX ds) hand the call to <home>/bin; ds.ps1 runs the app's ds.exe
    directly (see _powershell_launcher). A .cmd launcher cannot carry a newline inside an
    argument at all -- cmd.exe has cut the command line before the batch file runs, and
    nothing in it can tell -- so multi-line content must come from stdin, which a .cmd
    launcher does pass, or through ds.ps1 or ds.exe.
    """
    target = launcher_path(home)
    if IS_WINDOWS:
        return {
            "ds.cmd": f'@echo off\r\ncall "{target}" %*\r\n',
            "ds.ps1": _powershell_launcher(home),
        }
    return {"ds": f'#!/bin/sh\nexec "{target}" "$@"\n'}


_PINNED_HOME = re.compile(
    r"""DREAM_STUDIO_HOME\s*=\s*["']?([^"'\r\n]+?)["']?\s*$|--home\s+["']([^"']+)["']""",
    re.MULTILINE,
)

#: Where self-install records the launchers it repointed and where it saved each one.
REPOINTED_RECORD = "repointed-launchers.json"

#: The directory under state/backups that holds the saved launchers (never pruned).
LAUNCHER_BACKUPS = "launchers"


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _launcher_home(text: str) -> Path:
    """The home a launcher runs against: the one it pins, else the default home."""
    match = _PINNED_HOME.search(text)
    if match:
        return Path((match.group(1) or match.group(2)).strip()).expanduser()
    from core.config.paths import default_home

    return default_home()


def _path_launchers(home: Path) -> tuple[list[Path], list[dict[str, str]]]:
    """Dream Studio launchers in ~/.local/bin (`ds install-command`) that do not delegate
    to <home>/bin: (those running THIS home, to repoint; those pinned elsewhere, left).

    That directory usually comes first on PATH, so such a launcher keeps running a
    checkout after self-install. One pinned to ANOTHER home belongs to that home: sending
    it to this home's app would point its operator at a different authority.
    """
    local_bin = Path.home() / ".local" / "bin"
    target = str(launcher_path(home))
    stale: list[Path] = []
    left: list[dict[str, str]] = []
    for name in ("ds.cmd", "ds.ps1", "ds"):
        path = local_bin / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        owned = (
            "DREAM_STUDIO_SOURCE_ROOT" in text
            or "ds_entry.py" in text  # a launcher an earlier release wrote; the file is gone now
            or ("interfaces" in text and "ds.py" in text)
        )
        expected = delegating_launchers(home).get(name)
        if expected is not None and text.replace("\r\n", "\n") == expected.replace("\r\n", "\n"):
            continue  # already the launcher this version writes
        if target in text:
            # An earlier delegating launcher for this home. Left alone when this platform
            # writes none of that name; otherwise rewritten, so a launcher fix reaches
            # machines that already have one (the previous file is saved first).
            if expected is not None:
                stale.append(path)
            continue
        if not owned:
            continue
        pinned = _launcher_home(text)
        if _same_path(pinned, home):
            stale.append(path)
        else:
            left.append({"path": str(path), "home": str(pinned)})
    return stale, left


def stale_path_launchers(home: Path) -> list[Path]:
    """The ~/.local/bin launchers for THIS home that bypass <home>/bin."""
    return _path_launchers(home)[0]


def launcher_backups_root(home: Path) -> Path:
    """Where self-install saves the PATH launchers it repoints: state/backups/launchers/.

    Not inside a self-install-* authority backup, which retention removes: the saved copy
    is the only way back to a checkout launcher, and the record cites it by path.
    """
    return home / "state" / "backups" / LAUNCHER_BACKUPS


def _repoint_launchers(home: Path, saved_dir: Path, app_id: str, log: list[str]) -> list[dict]:
    """Repoint this home's PATH launchers to <home>/bin, saving each previous file in
    *saved_dir* and recording where in state/repointed-launchers.json."""
    content = delegating_launchers(home)
    repointed = []
    for path in stale_path_launchers(home):
        new = content.get(path.name)
        if new is None:
            # A launcher name this platform does not write (an extensionless `ds` on
            # Windows): batch content in it would not run. Reported, not rewritten.
            log.append(f"left {path}: no delegating launcher of that kind on this platform")
            continue
        saved = saved_dir / path.name
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, saved)
        path.write_text(new, encoding="utf-8", newline="")
        log.append(f"repointed {path} to {launcher_path(home)} (previous saved at {saved})")
        repointed.append({"path": str(path), "saved": str(saved), "written": new})
    if repointed:
        record = home / "state" / REPOINTED_RECORD
        record.write_text(
            json.dumps({"app_id": app_id, "launchers": repointed}, indent=2), encoding="utf-8"
        )
    return repointed


def _saved_launchers(home: Path) -> list[dict]:
    """The PATH launchers an install repointed, with where each previous file was saved.

    A rollback never puts them back: it always goes to another INSTALLED app, which wants
    the delegating launchers, and a restored checkout launcher would take PATH off the
    app the rollback just made current. They are reported so going back to a checkout
    stays a deliberate, manual step.
    """
    record = home / "state" / REPOINTED_RECORD
    if not record.is_file():
        return []
    return list(json.loads(record.read_text(encoding="utf-8")).get("launchers", []))


#: How many self-install and rollback authority backups a home keeps.
BACKUPS_KEPT = 5


def _self_install_backups(home: Path) -> list[Path]:
    """The authority backups self-install and rollback took (state/backups/self-install-*
    directories holding studio.db), newest first by when the copy was made."""
    root = home / "state" / "backups"
    if not root.is_dir():
        return []
    found = [
        p
        for p in root.iterdir()
        if p.is_dir() and p.name.startswith("self-install-") and (p / "studio.db").is_file()
    ]
    return sorted(found, key=lambda p: (p / "studio.db").stat().st_mtime, reverse=True)


def _cited_backups(home: Path) -> set[Path]:
    """The self-install-* backups state/repointed-launchers.json points into.

    Installs before the launcher copies moved to state/backups/launchers/ saved them
    inside the install's authority backup; that backup is kept while the record cites it.
    """
    root = (home / "state" / "backups").resolve()
    cited = set()
    for item in _saved_launchers(home):
        saved = Path(item.get("saved", "")).resolve()
        if root in saved.parents:
            cited.add(root / saved.relative_to(root).parts[0])
    return cited


def _backups_to_prune(home: Path, keep: int = BACKUPS_KEPT, *, adding: bool = False) -> list[Path]:
    """The self-install and rollback backups retention removes, oldest last.

    *adding*: the caller is about to take one more backup, which then counts as the
    newest of the *keep* (what a dry run asks before the copy exists).
    """
    kept = max(keep - 1 if adding else keep, 1)
    cited = _cited_backups(home)
    candidates = [p for p in _self_install_backups(home) if p.resolve() not in cited]
    return candidates[kept:]


def prune_self_install_backups(home: Path, keep: int = BACKUPS_KEPT) -> list[str]:
    """Remove all but the newest *keep* self-install and rollback backups; return them.

    Each is a full copy of the authority (about 1.5 GB at real size), and nothing ever
    removed one. Only those directories are candidates, the newest is always kept, one
    the repointed-launchers record cites is kept, and every other backup -- pre-restore
    copies, the pre-migration studio-pre-* files, the saved launchers, `ds backup`
    output -- is never touched.
    """
    root = home / "state" / "backups"
    removed = []
    for old in _backups_to_prune(home, keep):
        _remove_tree(old, root)
        removed.append(str(old))
    return removed


def _prune_steps(home: Path, *, adding: bool) -> list[dict]:
    """The dry-run lines for what retention removes after this run."""
    return [
        {
            "step": "prune-backup",
            "path": str(old),
            "detail": f"keeps the newest {BACKUPS_KEPT} self-install and rollback backups",
        }
        for old in _backups_to_prune(home, adding=adding)
    ]


def _stamp() -> str:
    """A UTC timestamp for a backup or build name, to the microsecond."""
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")


def _unused(path: Path) -> Path:
    """*path*, or *path*-2, -3, ... when it is taken: two runs at the same instant (or a
    clock that does not move) each get their own directory."""
    candidate, n = path, 1
    while candidate.exists():
        n += 1
        candidate = path.with_name(f"{path.name}-{n}")
    return candidate


def _assert_inside(path: Path, parent: Path) -> None:
    """Refuse to delete anything that is not strictly inside *parent*."""
    path = path.resolve()
    parent = parent.resolve()
    if path == parent or parent not in path.parents:
        raise SelfInstallError(f"refusing to remove {path}: not inside {parent}")


def _remove_tree(path: Path, parent: Path) -> None:
    """Remove a directory this module created (build dir, an incomplete app)."""
    _assert_inside(path, parent)
    if path.exists():
        shutil.rmtree(path)


def _read_link(link: Path) -> str | None:
    """The app id `current` points at, or None when there is no link yet."""
    if link.is_symlink() or (IS_WINDOWS and link.is_junction()):
        return Path(os.readlink(link)).name
    return None


def _make_link(link: Path, target: Path) -> None:
    """A directory junction on Windows (no admin needed), a symlink elsewhere."""
    if IS_WINDOWS:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _remove_link(link: Path) -> None:
    """Remove the link itself -- never what it points at."""
    if IS_WINDOWS and link.is_junction():
        os.rmdir(link)
    elif link.is_symlink():
        link.unlink()
    elif link.exists():
        raise SelfInstallError(f"{link} exists and is not a link; refusing to replace it")


def switch_current(app_root: Path, app_id: str) -> None:
    """Point app/current at app/<app_id>: build the new link first, then swap."""
    target = app_root / app_id
    current = app_root / CURRENT
    staged = app_root / f"{CURRENT}.new"
    if staged.is_symlink() or (IS_WINDOWS and staged.is_junction()):
        _remove_link(staged)
    _make_link(staged, target)
    if not IS_WINDOWS:
        os.replace(staged, current)
        return
    # A junction cannot be renamed over another, so the old one goes first; if the rename
    # then fails, the old link is put back rather than leaving no `current` at all.
    old_target = Path(os.readlink(current)) if current.is_junction() else None
    if old_target is not None or current.exists():
        _remove_link(current)
    try:
        os.rename(staged, current)
    except OSError:
        if old_target is not None:
            _make_link(current, old_target)
        raise


def app_record(app_dir: Path) -> dict[str, Any] | None:
    """app.json of a COMPLETE app (record and venv python both present), else None."""
    record = app_dir / APP_RECORD
    if not record.is_file() or not venv_python(app_dir / "venv").is_file():
        return None
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SelfInstallError(f"{record} is not valid JSON: {exc}") from exc
    return data if isinstance(data, dict) else None


def backup_authority(db_path: Path, backup_dir: Path) -> Path:
    """VACUUM INTO a consistent copy; `ds restore <dir> --execute` restores it."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / "studio.db"
    # A locking read, not an immutable one: hooks may be writing while the backup runs.
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0)
    try:
        conn.execute("VACUUM INTO ?", (str(dest),))
    finally:
        conn.close()
    return dest


def _run(cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None) -> str:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(cwd) if cwd else None,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip()[-3000:]
        raise SelfInstallError(f"{_shown(cmd)} failed (exit {proc.returncode}):\n{tail}")
    return proc.stdout


def _shown(cmd: list[str]) -> str:
    """The command as an operator can read it: a `-c` program is named, not pasted,
    and every argument after it is kept."""
    shown = []
    for i, part in enumerate(cmd):
        if i > 0 and cmd[i - 1] == "-c":
            shown.append("<inline program>")
        else:
            shown.append(f'"{part}"' if " " in part else part)
    return " ".join(shown)


def _app_env(home: Path) -> dict[str, str]:
    """Environment for running the NEW app against *home* -- nothing inherited that could
    point it at a checkout or at another home."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PYTHON", "DREAM_STUDIO")) and k != "DS_DREAM_STUDIO_HOME"
    }
    env["DREAM_STUDIO_HOME"] = str(home)
    db = home / "state" / "studio.db"
    env["DREAM_STUDIO_DB_PATH"] = str(db)
    env["PYTHONIOENCODING"] = "utf-8"
    # The one DREAM_STUDIO_* variable passed through: a deliberate, scoped opt-in to
    # create this home's authority (core.config.sqlite_bootstrap.CREATE_AUTHORITY_ENV).
    wanted = os.environ.get("DREAM_STUDIO_CREATE_AUTHORITY")
    if wanted and Path(wanted).expanduser().resolve() == db.resolve():
        env["DREAM_STUDIO_CREATE_AUTHORITY"] = str(db)
    return env


_MIGRATE_PROBE = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "from core.config.paths import code_root\n"
    "from core.config.sqlite_bootstrap import (bootstrap_database, carry_over_activation,"
    " latest_migration_version)\n"
    "db = Path(sys.argv[1])\n"
    "v = bootstrap_database(db)\n"
    "carried = carry_over_activation(db)\n"
    "print(json.dumps({'schema_version': v, 'latest': latest_migration_version(),"
    " 'activation_carried_over': carried, 'code_root': str(code_root())}))\n"
)

#: Run by the PREVIOUS app, which may predate any helper module, so it is self-contained.
#: Immutable when nothing can be writing (no WAL content, no -shm), so it leaves no -wal/-shm
#: behind; a live writer's -shm sends it to a plain mode=ro open.
_SCHEMA_PROBE = (
    "import json, os, sqlite3, sys\n"
    "from pathlib import Path\n"
    "from core.config.sqlite_bootstrap import latest_migration_version\n"
    "db = Path(sys.argv[1])\n"
    "wal = Path(str(db) + '-wal')\n"
    "shm = Path(str(db) + '-shm')\n"
    "busy = (wal.is_file() and wal.stat().st_size > 0) or shm.exists()\n"
    "flags = 'mode=ro' if busy else 'mode=ro&immutable=1'\n"
    "c = sqlite3.connect(db.as_uri() + '?' + flags, uri=True)\n"
    "v = c.execute('SELECT MAX(version) FROM _schema_version').fetchone()[0] or 0\n"
    "c.close()\n"
    "print(json.dumps({'schema_version': v, 'latest': latest_migration_version()}))\n"
)


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


@dataclass
class SelfInstallPlan:
    home: Path
    repo: Path
    ref: str
    sha: str
    version: str
    stamp: str = field(default_factory=lambda: _stamp())
    #: The `ds-rs` binary to install into <home>/bin (None: install without one; the
    #: launchers then run Python for everything). Set by the command, from `locate_ds_rs`.
    ds_rs: Path | None = None

    @property
    def app_id(self) -> str:
        return f"{self.version}-{self.sha[:10]}"

    @property
    def app_root(self) -> Path:
        return self.home / APP_DIRNAME

    @property
    def app_dir(self) -> Path:
        return self.app_root / self.app_id

    @property
    def build_dir(self) -> Path:
        return self.app_root / f".build-{self.app_id}-{self.stamp}"

    @property
    def db_path(self) -> Path:
        return self.home / "state" / "studio.db"

    @property
    def backup_dir(self) -> Path:
        return self.home / "state" / "backups" / f"self-install-{self.app_id}-{self.stamp}"

    @property
    def launcher_backup_dir(self) -> Path:
        return launcher_backups_root(self.home) / self.stamp

    def _repoint_steps(self) -> list[dict]:
        """The PATH launchers the install rewrites, and the record of where each is saved.
        A launcher name this platform does not write is left (and logged) by the run."""
        content = delegating_launchers(self.home)
        steps = [
            {
                "step": "repoint-launcher",
                "path": str(p),
                "detail": (
                    f"a Dream Studio launcher on PATH for this home that bypasses "
                    f"{launcher_path(self.home)}; the previous file is saved at "
                    f"{self.launcher_backup_dir / p.name}"
                ),
                "content": content[p.name],
            }
            for p in stale_path_launchers(self.home)
            if p.name in content
        ]
        if steps:
            steps.append(
                {
                    "step": "record-repointed-launchers",
                    "path": str(self.home / "state" / REPOINTED_RECORD),
                    "detail": "which launchers were repointed and where each previous file is",
                }
            )
        return steps

    def _ds_rs_steps(self) -> list[dict]:
        if self.ds_rs is None:
            return []
        return [
            {
                "step": "install-ds-rs",
                "path": str(ds_rs_path(self.home)),
                "detail": f"copy of {self.ds_rs} (sha256 {_sha256(self.ds_rs)}), staged beside it "
                "and swapped in whole, before the launcher that calls it is written",
            }
        ]

    def writes(self, *, reuse: bool, db_exists: bool, current: str | None) -> list[dict]:
        """Every write the install makes, in order -- what --dry-run prints."""
        steps: list[dict] = []
        repoint = self._repoint_steps()
        pre_migration = self._pre_migration_backup() if db_exists else None
        if not reuse:
            steps += [
                {
                    "step": "export",
                    "path": str(self.build_dir / "src"),
                    "detail": f"git archive {self.sha} (tracked files of the commit only)",
                },
                {"step": "build-wheel", "path": str(self.build_dir / "dist")},
                {"step": "create-venv", "path": str(self.app_dir / "venv")},
                {
                    "step": "install",
                    "path": str(self.app_dir / "venv"),
                    "detail": "pip install -r requirements.lock <wheel> (non-editable)",
                },
                {
                    "step": "home-marker",
                    "path": str(self.app_dir / "venv" / APP_HOME_MARKER),
                    "content": str(self.home),
                },
                {
                    "step": "app-record",
                    "path": str(self.app_dir / APP_RECORD),
                    "detail": "written last: an app without it is incomplete and rebuilt",
                },
                {"step": "remove-build-dir", "path": str(self.build_dir)},
            ]
        else:
            steps.append(
                {
                    "step": "reuse-app",
                    "path": str(self.app_dir),
                    "detail": "already built and complete for this commit",
                }
            )
        steps.append(
            {
                "step": "smoke-test",
                "path": str(venv_ds(self.app_dir / "venv")),
                "detail": "ds --help from the new app (writes nothing)",
            }
        )
        if db_exists:
            steps.append(
                {
                    "step": "backup-authority",
                    "path": str(self.backup_dir / "studio.db"),
                    "detail": f"VACUUM INTO from {self.db_path}",
                }
            )
        if pre_migration:
            steps.append(pre_migration)
        steps.append(
            {
                "step": "migrate-authority",
                "path": str(self.db_path),
                "detail": "bootstrap_database() run by the NEW app"
                + (
                    "; records the activation an older install made in its tree, if any"
                    if db_exists
                    else " (creates it: a new home with no authority yet)"
                ),
            }
        )
        carry = self._activation_carry_over() if db_exists else None
        if carry:
            steps.append(carry)
        if current and current != self.app_id:
            steps.append(
                {
                    "step": "record-previous",
                    "path": str(self.app_root / PREVIOUS),
                    "content": current,
                }
            )
        steps += [
            {
                "step": "switch-current",
                "path": str(self.app_root / CURRENT),
                "detail": f"{'junction' if IS_WINDOWS else 'symlink'} -> {self.app_dir}",
            },
            {
                "step": "installed-version",
                "path": str(self.home / "state" / "installed-version"),
                "content": f"{self.version} {self.sha}",
            },
            *self._ds_rs_steps(),
            {
                "step": "launcher",
                "path": str(launcher_path(self.home)),
                "content": launcher_content(self.home),
            },
            *repoint,
            {
                "step": "record-counts",
                "path": str(self.home / "state" / "authority-counts.json"),
                "detail": "business row counts: the baseline `ds doctor` warns against",
            },
        ]
        # Retention: the install adds one backup (when there is an authority to back up),
        # then keeps the newest BACKUPS_KEPT.
        steps += _prune_steps(self.home, adding=db_exists)
        return steps

    def _git_show(self, rel: str) -> str | None:
        proc = subprocess.run(
            ["git", "-C", str(self.repo), "show", f"{self.sha}:{rel}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return proc.stdout if proc.returncode == 0 else None

    def _pre_migration_backup(self) -> dict | None:
        """The studio-pre-N backup run_migrations itself takes before applying anything
        to a live authority, when the commit being installed ships migrations it lacks."""
        listing = subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "ls-tree",
                "--name-only",
                self.sha,
                "core/event_store/migrations/",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).stdout.split()
        versions = [
            int(Path(n).name.split("_", 1)[0])
            for n in listing
            if Path(n).name[:1].isdigit() and n.endswith(".sql")
        ]
        if not versions:
            return None
        released_text = self._git_show("core/event_store/migrations/.released_version") or ""
        released = int(released_text.strip()) if released_text.strip().isdigit() else max(versions)
        activated = self.db_path.parent / "migrations-activated-version"
        if activated.is_file() and activated.read_text(encoding="utf-8").strip().isdigit():
            released = max(released, int(activated.read_text(encoding="utf-8").strip()))
        from core.config.sqlite_readonly import connect_read_only

        conn = connect_read_only(self.db_path, leave_no_trace=True)
        try:
            has = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_schema_version'"
            ).fetchone()
            applied = (
                conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] or 0
                if has
                else 0
            )
        finally:
            conn.close()
        target = min(released, max(versions))
        if applied >= target:
            return None
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        return {
            "step": "pre-migration-backup",
            "path": str(self.home / "state" / "backups" / f"studio-pre-{applied + 1}-{stamp}.db"),
            "detail": f"taken by run_migrations before applying {applied + 1}..{target}",
        }

    def _activation_carry_over(self) -> dict | None:
        """The migrations-activated-version write carry_over_activation() makes, if any:
        an authority past the new app's shipped sentinel with no activation record."""
        activated = self.db_path.parent / "migrations-activated-version"
        if activated.is_file():
            return None
        released_text = (
            self._git_show("core/event_store/migrations/.released_version") or ""
        ).strip()
        if not released_text.isdigit():
            return None
        from core.config.sqlite_readonly import connect_read_only

        conn = connect_read_only(self.db_path, leave_no_trace=True)
        try:
            has = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_schema_version'"
            ).fetchone()
            applied = (
                conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0] or 0
                if has
                else 0
            )
        finally:
            conn.close()
        if applied <= int(released_text):
            return None
        return {
            "step": "carry-over-activation",
            "path": str(activated),
            "content": str(applied),
            "detail": (
                f"the authority is at schema {applied}, past the app's released "
                f"{released_text}, with no activation record: an older install activated it "
                "in its own tree"
            ),
        }


def _relative_or_name(target: Path, root: Path) -> str:
    try:
        return target.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return target.name


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _check_ds_rs(binary: Path) -> None:
    """The binary must be a `ds-rs` that knows the `ds` surface: `ds-rs ds --routes` exits 0
    and prints a JSON list. A binary built before that surface existed exits 2, which every
    launcher treats as "run Python", so installing it would be a silent no-op."""
    try:
        proc = subprocess.run(
            [str(binary), "ds", "--routes"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SelfInstallError(f"{binary} cannot be run: {exc}") from exc
    try:
        routes = json.loads(proc.stdout)
    except ValueError:
        routes = None
    if proc.returncode != 0 or not isinstance(routes, list):
        raise SelfInstallError(
            f"{binary} is not a ds-rs this install can use: `ds-rs ds --routes` exited "
            f"{proc.returncode} and printed {proc.stdout.strip()[:200]!r}. It is built from a "
            "source older than the `ds` surface (rust/ds-cli/src/compat.rs); rebuild it with "
            "`cargo build --release -p ds-cli` in rust/."
        )


def locate_ds_rs(
    repo: Path, *, sha: str, explicit: Path | None = None, build: bool = False
) -> Path:
    """The `ds-rs` binary to install, or SelfInstallError saying where it looked.

    In order: the path given, `DS_RS_BIN`, `<repo>/rust/target/release/ds-rs`. With *build*,
    that release binary is built first (`cargo build --release -p ds-cli` in `<repo>/rust`);
    the checkout is built, so a build is refused when the commit being installed is not the
    one checked out. Whatever is found must pass `_check_ds_rs`.
    """
    name = ds_rs_name()
    release = repo / "rust" / "target" / "release" / name
    if build:
        head = _git(repo, "rev-parse", "HEAD").strip()
        if head != sha:
            raise SelfInstallError(
                f"--build-ds-rs builds the checkout at {head[:10]}, but the commit being "
                f"installed is {sha[:10]}: check that commit out, or build it yourself and "
                "pass --ds-rs <binary>."
            )
        cargo = shutil.which("cargo")
        if cargo is None:
            raise SelfInstallError(
                "--build-ds-rs needs `cargo` on PATH (install Rust from https://rustup.rs), "
                "or pass --ds-rs <binary>."
            )
        _run([cargo, "build", "--release", "-p", "ds-cli"], cwd=repo / "rust")
    if explicit is not None:
        found: Path | None = explicit if explicit.is_file() else None
        looked = [str(explicit)]
    else:
        named = os.environ.get("DS_RS_BIN")
        candidates = ([Path(named)] if named else []) + [release]
        found = next((c for c in candidates if c.is_file()), None)
        looked = [str(c) for c in candidates]
    if found is None:
        raise SelfInstallError(
            "refusing to install without the Rust `ds-rs` binary: none found (looked at "
            + ", ".join(looked)
            + "). Build it (`ds self-install --build-ds-rs ...`, or `cargo build --release "
            "-p ds-cli` in rust/), point at one (`--ds-rs <binary>` or DS_RS_BIN), or install "
            "without it on purpose (`--no-ds-rs`: every command then runs in Python)."
        )
    found = found.resolve()
    _check_ds_rs(found)
    return found


def _install_ds_rs(plan: SelfInstallPlan, log: list[str]) -> dict[str, str]:
    """Copy plan.ds_rs to <home>/bin/ds-rs, staged beside it and swapped in whole."""
    assert plan.ds_rs is not None
    dest = ds_rs_path(plan.home)
    dest.parent.mkdir(parents=True, exist_ok=True)
    staged = dest.with_name(dest.name + ".new")
    shutil.copy2(plan.ds_rs, staged)
    if not IS_WINDOWS:
        staged.chmod(0o755)
    digest = _sha256(plan.ds_rs)
    try:
        if _sha256(staged) != digest:
            raise SelfInstallError(f"the copy of {plan.ds_rs} at {staged} differs from it")
        os.replace(staged, dest)
    except PermissionError as exc:
        raise SelfInstallError(
            f"cannot replace {dest}: it is in use ({exc}). Stop the `ds-rs` process running it, "
            "then install again."
        ) from exc
    finally:
        staged.unlink(missing_ok=True)
    log.append(f"ds-rs {dest} (sha256 {digest})")
    return {"path": str(dest), "source": str(plan.ds_rs), "sha256": digest}


def resolve_plan(*, home: Path, repo: Path, ref: str) -> SelfInstallPlan:
    """Validate the source and resolve what would be installed. Writes nothing."""
    top = Path(_git(repo, "rev-parse", "--show-toplevel").strip())
    dirty = [
        line
        for line in _git(top, "status", "--porcelain").splitlines()
        if not line.startswith("??")
    ]
    if dirty:
        raise SelfInstallError(
            f"refusing to install from a dirty tree ({top}): {len(dirty)} tracked change(s), "
            f"e.g. {dirty[0].strip()}. Commit or stash them; the app is built from a commit "
            "(git archive), so uncommitted work would silently not be in it."
        )
    sha = _git(top, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    version = _git(top, "show", f"{sha}:VERSION").strip()
    if not version:
        raise SelfInstallError(f"VERSION is empty at {sha}")
    return SelfInstallPlan(
        home=home.resolve(),
        repo=top,
        ref=ref,
        sha=sha,
        version=version,
    )


# ---------------------------------------------------------------------------
# Execute
# ---------------------------------------------------------------------------


def export_commit(repo: Path, sha: str, dest: Path, archive: Path) -> None:
    """The tracked files of commit *sha*, via `git archive` -- never the working tree."""
    _git(repo, "archive", "--format=zip", "-o", str(archive), sha)
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(dest)


def _live_app_refusal(plan: SelfInstallPlan) -> str | None:
    """Why the app directory cannot be rebuilt, when it is the live app with no record.

    Never rmtree the app every hook and the launcher are running from: an incomplete
    record on the live app is repaired by moving `current` elsewhere first.
    """
    live = plan.app_root / CURRENT
    if not plan.app_dir.exists():
        return None
    if not (live.exists() or live.is_junction() or live.is_symlink()):
        return None
    if live.resolve() != plan.app_dir.resolve():
        return None
    previous_file = plan.app_root / PREVIOUS
    previous = previous_file.read_text(encoding="utf-8").strip() if previous_file.is_file() else ""
    rollback = (
        f" or roll back to {previous} (`ds --home {plan.home} self-install --rollback --execute`)"
        if previous
        else ""
    )
    return (
        f"{plan.app_dir} is the live app (app/current points at it) but has no {APP_RECORD}; "
        "refusing to remove and rebuild it under running hooks. Move `current` off it first: "
        f"install another commit (`ds --home {plan.home} self-install --repo <checkout> --ref <ref> "
        "--execute`)"
        f"{rollback}; then this commit can be installed again."
    )


def _build_app(plan: SelfInstallPlan, log: list[str]) -> None:
    plan.app_root.mkdir(parents=True, exist_ok=True)
    refusal = _live_app_refusal(plan)
    if refusal:
        raise SelfInstallError(refusal)
    # The venv is built where it will live: a venv is not relocatable (its console
    # scripts embed the interpreter's absolute path), so building it elsewhere and
    # renaming it into place leaves every ds.exe pointing at a directory that is gone.
    # app.json is written last; a directory without it is an interrupted build.
    if plan.app_dir.exists():
        _remove_tree(plan.app_dir, plan.app_root)
        log.append(f"removed incomplete {plan.app_dir.name} from an earlier run")
    src = plan.build_dir / "src"
    dist = plan.build_dir / "dist"
    src.mkdir(parents=True)
    try:
        export_commit(plan.repo, plan.sha, src, plan.build_dir / "src.zip")
        log.append(f"exported {plan.sha} to {src}")

        wheel_cmd = [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--quiet",
            "--disable-pip-version-check",
            "-w",
            str(dist),
            str(src),
        ]
        import importlib.util

        if all(importlib.util.find_spec(m) for m in ("setuptools", "wheel")):
            # Build offline with what this interpreter has; otherwise pip's isolated
            # build fetches setuptools itself.
            wheel_cmd.insert(5, "--no-build-isolation")
        _run(wheel_cmd, cwd=plan.build_dir)
        wheel = next(dist.glob("dream_studio-*.whl"))
        log.append(f"built {wheel.name}")

        venv = plan.app_dir / "venv"
        _run([sys.executable, "-m", "venv", str(venv)])
        py = venv_python(venv)
        install = [str(py), "-m", "pip", "install", "--quiet", "--disable-pip-version-check"]
        lock = src / "requirements.lock"
        if lock.is_file():
            install += ["-r", str(lock)]
        _run([*install, str(wheel)], cwd=plan.build_dir)
        log.append(f"installed {wheel.name} into {venv}")

        (venv / APP_HOME_MARKER).write_text(str(plan.home) + "\n", encoding="utf-8")
        (plan.app_dir / APP_RECORD).write_text(
            json.dumps(
                {
                    "app_id": plan.app_id,
                    "version": plan.version,
                    "sha": plan.sha,
                    "ref": plan.ref,
                    "source_repo": str(plan.repo),
                    "wheel": wheel.name,
                    "built_at": datetime.now(UTC).isoformat(),
                    "python": str(py),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        log.append(f"app ready at {plan.app_dir}")
    except Exception:
        if plan.app_dir.exists():
            _remove_tree(plan.app_dir, plan.app_root)
        raise
    finally:
        _remove_tree(plan.build_dir, plan.app_root)


def _activate(
    plan_home: Path,
    app_root: Path,
    app_dir: Path,
    *,
    version: str,
    sha: str,
    current: str | None,
    log: list[str],
) -> None:
    """Switch current, record previous, write installed-version and the launcher."""
    if current and current != app_dir.name:
        (app_root / PREVIOUS).write_text(current + "\n", encoding="utf-8")
    switch_current(app_root, app_dir.name)
    log.append(f"current -> {app_dir.name}")
    state = plan_home / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "installed-version").write_text(f"{version} {sha}\n", encoding="utf-8")
    launcher = launcher_path(plan_home)
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(launcher_content(plan_home), encoding="utf-8", newline="")
    if not IS_WINDOWS:
        launcher.chmod(0o755)
    log.append(f"launcher {launcher}")


def self_install(plan: SelfInstallPlan, *, dry_run: bool) -> dict[str, Any]:
    current = _read_link(plan.app_root / CURRENT)
    reuse = app_record(plan.app_dir) is not None
    db_exists = plan.db_path.exists()
    base = {
        "model_name": "dream_studio_self_install",
        "home": str(plan.home),
        "source_repo": str(plan.repo),
        "ref": plan.ref,
        "sha": plan.sha,
        "version": plan.version,
        "app_id": plan.app_id,
        "current_before": current,
    }
    # THE GUARD RUNS FIRST, dry run included: a dry run that promised to create an
    # authority the real run then refused to create was a plan nobody could follow.
    from core.config.sqlite_bootstrap import AuthorityRefusedError, assert_may_create_database

    try:
        assert_may_create_database(plan.db_path)
    except AuthorityRefusedError as exc:
        return {
            **base,
            "ok": False,
            "dry_run": dry_run,
            "switched": False,
            "current_after": current,
            "error": (
                f"{exc} self-install never creates an authority in a home that has had one "
                "except that way; it migrates the one that is there."
            ),
        }
    # EVERY REFUSAL THE REAL RUN MAKES, THE DRY RUN MAKES TOO. A dry run that said ok:true
    # over a drop, or planned a fresh venv where the real run refused to touch the live app,
    # was a plan nobody could follow.
    #
    # A DROP STOPS THE INSTALL. Counts below the recorded baseline mean business data went
    # missing since the last check; installing over that, then recording the smaller
    # numbers as the new baseline, would bury the loss.
    from core.health.authority_data import authority_data_check, drops, empty_without_baseline

    before = authority_data_check(plan.home, plan.db_path)
    refusal = None
    if db_exists and empty_without_baseline(before):
        # What a REPLACED authority looks like. Installing over it and recording zeros as
        # the baseline would make the next doctor say pass. Only a run that creates the
        # authority records its empty counts without asking.
        refusal = (
            "refusing to install: this installed home's authority exists but holds no "
            "projects, work orders, tasks or events, and no counts were ever recorded. If it "
            "had data it was replaced: restore it (`ds --home "
            f"{plan.home} restore <dir> --execute`). If it is meant to be empty, record that "
            f"with `ds --home {plan.home} doctor --record-counts`, then run self-install again."
        )
    elif drops(before):
        refusal = (
            "refusing to install: the authority's business counts dropped since the last "
            f"baseline ({'; '.join(drops(before))}). Restore from a backup, or record the "
            "new counts deliberately with `ds doctor --record-counts --accept-drop`, then "
            "run self-install again."
        )
    elif not reuse:
        refusal = _live_app_refusal(plan)
    if refusal:
        return {
            **base,
            "ok": False,
            "dry_run": dry_run,
            "switched": False,
            "current_after": current,
            "error": refusal,
        }
    try:
        writes = plan.writes(reuse=reuse, db_exists=db_exists, current=current)
    except sqlite3.DatabaseError as exc:
        from core.config.sqlite_bootstrap import unreadable_authority_message

        return {
            **base,
            "ok": False,
            "dry_run": dry_run,
            "switched": False,
            "current_after": current,
            "error": unreadable_authority_message(plan.db_path, exc),
        }
    if dry_run:
        return {**base, "ok": True, "dry_run": True, "writes": writes}

    log: list[str] = []
    installed_rs: dict[str, str] | None = None
    try:
        if not reuse:
            _build_app(plan, log)
        venv = plan.app_dir / "venv"
        env = _app_env(plan.home)
        _run([str(venv_ds(venv)), "--help"], env=env, cwd=plan.app_root)
        log.append("smoke test: ds --help ok")
        backup = None
        if db_exists:
            backup = backup_authority(plan.db_path, plan.backup_dir)
            log.append(f"authority backed up to {backup}")
        plan.db_path.parent.mkdir(parents=True, exist_ok=True)
        migrated = json.loads(
            _run(
                [str(venv_python(venv)), "-I", "-c", _MIGRATE_PROBE, str(plan.db_path)],
                env=env,
                cwd=plan.app_root,
            )
            .strip()
            .splitlines()[-1]
        )
        log.append(
            f"authority at schema {migrated['schema_version']} (app ships {migrated['latest']})"
            + (
                "; the newer migrations are unreleased: apply them when ready with "
                f"`ds --home {plan.home} migrate activate --confirm`"
                if migrated["schema_version"] < migrated["latest"]
                else ""
            )
        )
        # Before the launcher that calls it is written, and before `current` moves: a failure
        # here still switches nothing.
        if plan.ds_rs is not None:
            installed_rs = _install_ds_rs(plan, log)
    except Exception as exc:
        return {
            **base,
            "ok": False,
            "dry_run": False,
            "switched": False,
            "error": str(exc),
            "log": log,
            "current_after": current,
        }

    _activate(
        plan.home,
        plan.app_root,
        plan.app_dir,
        version=plan.version,
        sha=plan.sha,
        current=current,
        log=log,
    )

    # Record the post-install counts as the baseline `ds doctor` warns against. A drop
    # was refused before anything ran, so this never records over one.
    from core.health.authority_data import record_counts

    authority = authority_data_check(plan.home, plan.db_path)
    if authority["readable"] and not drops(authority):
        authority["recorded"] = record_counts(plan.home, plan.db_path)

    pruned = prune_self_install_backups(plan.home)
    for path in pruned:
        log.append(f"removed old backup {path} (keeping the newest {BACKUPS_KEPT})")
    repointed = _repoint_launchers(plan.home, plan.launcher_backup_dir, plan.app_id, log)
    left = _path_launchers(plan.home)[1]

    return {
        **base,
        "ok": True,
        "dry_run": False,
        "switched": True,
        "current_after": plan.app_id,
        "backup": str(backup) if backup else None,
        "migration": migrated,
        "authority_data": authority,
        "ds_rs": installed_rs,
        "repointed_launchers": repointed,
        "left_launchers": left,
        "pruned_backups": pruned,
        "log": log,
    }


def rollback(home: Path, *, dry_run: bool) -> dict[str, Any]:
    """Switch current back to the app recorded in app/previous."""
    home = home.resolve()
    app_root = home / APP_DIRNAME
    current = _read_link(app_root / CURRENT)
    try:
        previous = (app_root / PREVIOUS).read_text(encoding="utf-8").strip()
    except OSError:
        previous = ""
    base = {
        "model_name": "dream_studio_self_install_rollback",
        "home": str(home),
        "current_before": current,
        "rollback_to": previous or None,
    }
    if not previous:
        return {
            **base,
            "ok": False,
            "error": (
                f"no previous app recorded in {app_root / PREVIOUS}: this home has had one "
                "installed app, so there is nothing to roll back to. To run another version, "
                f"install it from a checkout: `ds --home {home} self-install --repo <checkout> --ref <ref> "
                "--execute`."
            ),
        }
    if not APP_ID.fullmatch(previous):
        return {
            **base,
            "ok": False,
            "error": f"{app_root / PREVIOUS} does not hold a bare app id: {previous!r}",
        }
    record = app_record(app_root / previous)
    if record is None:
        return {**base, "ok": False, "error": f"{app_root / previous} is missing or incomplete"}
    db_path = home / "state" / "studio.db"
    backup_dir = _unused(
        home / "state" / "backups" / f"self-install-rollback-{previous}-{_stamp()}"
    )
    writes = [
        {
            "step": "check-schema",
            "path": str(db_path),
            "detail": "the previous app must ship every migration the authority has",
        },
        {"step": "backup-authority", "path": str(backup_dir / "studio.db")},
        {"step": "record-previous", "path": str(app_root / PREVIOUS), "content": current or ""},
        {"step": "switch-current", "path": str(app_root / CURRENT), "detail": f"-> {previous}"},
        {
            "step": "installed-version",
            "path": str(home / "state" / "installed-version"),
            "content": f"{record['version']} {record['sha']}",
        },
        {"step": "launcher", "path": str(launcher_path(home)), "content": launcher_content(home)},
        *_prune_steps(home, adding=db_path.exists()),
    ]
    saved = _saved_launchers(home)
    if dry_run:
        return {
            **base,
            "ok": True,
            "dry_run": True,
            "writes": writes,
            "saved_launchers": [{"path": i["path"], "saved": i["saved"]} for i in saved],
        }
    log: list[str] = []
    backup = None
    if db_path.exists():
        venv = app_root / previous / "venv"
        probe = json.loads(
            _run(
                [str(venv_python(venv)), "-I", "-c", _SCHEMA_PROBE, str(db_path.resolve())],
                env=_app_env(home),
                cwd=app_root,
            )
            .strip()
            .splitlines()[-1]
        )
        if probe["schema_version"] > probe["latest"]:
            return {
                **base,
                "ok": False,
                "switched": False,
                "error": (
                    f"the authority is at schema {probe['schema_version']} but {previous} ships "
                    f"migrations only to {probe['latest']}; it cannot open it. Restore the backup "
                    f"taken before the upgrade (under {home / 'state' / 'backups'}, "
                    f"self-install-*) with `ds --home {home} restore <dir> --execute`, then "
                    "roll back."
                ),
            }
        backup = backup_authority(db_path, backup_dir)
        log.append(f"authority backed up to {backup}")
    _activate(
        home,
        app_root,
        app_root / previous,
        version=record["version"],
        sha=record["sha"],
        current=current,
        log=log,
    )
    pruned = prune_self_install_backups(home)
    for path in pruned:
        log.append(f"removed old backup {path} (keeping the newest {BACKUPS_KEPT})")
    return {
        **base,
        "ok": True,
        "dry_run": False,
        "switched": True,
        "current_after": previous,
        "saved_launchers": [{"path": item["path"], "saved": item["saved"]} for item in saved],
        "pruned_backups": pruned,
        "backup": str(backup) if backup else None,
        "log": log,
    }


def default_repo() -> Path | None:
    """The checkout this `ds` runs from, if it runs from one."""
    from core.config.paths import code_root, is_source_checkout

    return code_root() if is_source_checkout() else None
