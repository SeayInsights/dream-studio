"""`ds backup`, `ds restore-check` and `ds restore` through both implementations.

Machine-specific, like `test_ds_rust_routing.py`: it needs the `ds-rs` binary (`DS_RS_BIN`), is
marked install_check and fails (never skips) when the binary is absent.

    DS_RS_BIN=rust/target/debug/ds-rs py -m pytest -m install_check tests/install_checks/test_ds_rust_routing_install.py

These commands print absolute paths, so the two implementations run on THE SAME directory: a
template home is copied into a box, the box is snapshotted, Python runs (forced) and its stdout,
exit code and the tree it left are recorded, the box is put back from the snapshot, and `ds-rs ds`
runs. Standard output is compared byte for byte, line endings included. The one thing that
cannot be equal is the clock: a backup id is `backup-<UTC second>`, so the second is replaced by
a placeholder in the output and in the tree (names and `created_at`), after checking it is a
real timestamp within a minute of now.

Lines Rust declines (exit 78, nothing printed, nothing written) are run through the launcher
too: `ds.py` must hand them to Python, which answers as if Rust were absent.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from interfaces.cli import ds_route
from tests.install_checks.test_ds_rust_routing import (
    DS_PY,
    _ds,
    _env,
    recording_wrapper,
)

pytestmark = pytest.mark.install_check

STAMP = re.compile(rb"backup-(\d{8}T\d{6}Z)")


@pytest.fixture(scope="module")
def real_rs() -> Path:
    named = os.environ.get("DS_RS_BIN")
    assert named and Path(named).is_file(), "ds-rs is not built: set DS_RS_BIN to the binary"
    return Path(named)


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    """A home with a real authority (made by Python) and a files database."""
    root = tmp_path_factory.mktemp("template")
    home = root / "home"
    (root / "userprofile").mkdir()
    done = _ds(["--home", str(home), "migrate", "init"], root, DS_FORCE_PYTHON="1")
    assert done.returncode == 0, done.stderr.decode()
    (home / "state" / "files.db").write_bytes(b"files database bytes")
    return root


def _normalised(data: bytes) -> bytes:
    for stamp in STAMP.findall(data):
        taken = datetime.strptime(stamp.decode(), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        assert abs((datetime.now(UTC) - taken).total_seconds()) < 120, stamp
    return STAMP.sub(b"backup-<TS>", data)


def tree(box: Path) -> dict[str, object]:
    """Every path under the box: size, content digest (manifests as normalised values), mtime."""
    out: dict[str, object] = {}
    for path in sorted(box.rglob("*")):
        rel = _normalised(path.relative_to(box).as_posix().encode()).decode()
        if path.is_dir():
            out[rel] = "dir"
            continue
        data = path.read_bytes()
        if path.name == "backup-manifest.json":
            doc = json.loads(data)
            assert datetime.fromisoformat(doc.pop("created_at")).tzinfo is not None
            doc["backup_id"] = _normalised(doc["backup_id"].encode()).decode()
            # A text-mode write: CRLF on Windows only.
            assert (b"\r\n" in data) == (os.name == "nt"), data[:60]
            out[rel] = {"manifest": doc, "size_without_crlf": len(data.replace(b"\r\n", b"\n"))}
        else:
            out[rel] = {
                "sha": hashlib.sha256(data).hexdigest(),
                "mtime": int(path.stat().st_mtime),
            }
    return out


def _run_python(args: list[str], box: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(DS_PY), *args],
        env=_env(box, DS_FORCE_PYTHON="1"),
        capture_output=True,
        timeout=300,
        check=False,
        cwd=box,
    )


def _run_rust(rs: Path, args: list[str], box: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(rs), "ds", *args],
        env=_env(box),
        capture_output=True,
        timeout=300,
        check=False,
        cwd=box,
    )


def make_box(template: Path, tmp_path: Path, setup) -> tuple[Path, Path]:
    box = tmp_path / "box"
    shutil.copytree(template, box)
    setup(box)
    snapshot = tmp_path / "snapshot"
    shutil.copytree(box, snapshot, copy_function=shutil.copy2)
    return box, snapshot


def restore_box(box: Path, snapshot: Path) -> None:
    shutil.rmtree(box)
    shutil.copytree(snapshot, box, copy_function=shutil.copy2)


def compare(template, tmp_path, rs, line, setup=lambda box: None):
    """`line` (a function of the box) through both; fail on any difference."""
    box, snapshot = make_box(template, tmp_path, setup)
    args = line(box)
    py = _run_python(args, box)
    after_py = tree(box)
    restore_box(box, snapshot)
    got = _run_rust(rs, args, box)
    assert got.returncode != ds_route.NOT_ROUTED, (args, got.stderr.decode())
    assert _normalised(got.stdout) == _normalised(py.stdout), (got.stdout, py.stdout)
    assert got.returncode == py.returncode
    assert tree(box) == after_py
    return py


def declined(template, tmp_path, rs, line, setup=lambda box: None, asked=True):
    """`line` makes Rust decline (78, no output, no writes); the launcher then gives Python's answer."""
    box, snapshot = make_box(template, tmp_path, setup)
    args = line(box)
    before = tree(box)
    direct = _run_rust(rs, args, box)
    assert direct.returncode == ds_route.NOT_ROUTED and direct.stdout == b"", (args, direct)
    assert tree(box) == before, "a declined line wrote something"
    wrapper, log = recording_wrapper(tmp_path, rs)
    routed = subprocess.run(
        [sys.executable, str(DS_PY), *args],
        env=_env(box, DS_RS_BIN=str(wrapper)),
        capture_output=True,
        timeout=300,
        check=False,
        cwd=box,
    )
    after_routed = tree(box)
    assert log.exists() == asked, "Rust was asked first" if asked else "Rust was asked"
    restore_box(box, snapshot)
    forced = _run_python(args, box)
    assert (_normalised(routed.stdout), routed.returncode) == (
        _normalised(forced.stdout),
        forced.returncode,
    )
    assert after_routed == tree(box)


def _with_backup(box: Path) -> None:
    """A backup of the box's home, made by Python, in the default place."""
    done = _run_python(["--home", str(box / "home"), "backup", "--execute"], box)
    assert done.returncode == 0, done.stderr.decode()


def _the_backup(box: Path) -> Path:
    (found,) = (box / "home" / "backups").iterdir()
    return found


def _stale_sidecars(box: Path) -> None:
    state = box / "home" / "state"
    (state / "studio.db-wal").write_bytes(b"stale wal")
    (state / "studio.db-shm").write_bytes(b"stale shm")
    (state / "files.db-wal").write_bytes(b"stale files wal")


def _backup_then_change_state(box: Path) -> None:
    _with_backup(box)
    (box / "home" / "state" / "files.db").write_bytes(b"files changed after the backup")
    _stale_sidecars(box)


def _aliased(home: Path) -> str:
    """The home spelled another way: other letter case on Windows, through a symlink elsewhere."""
    if os.name == "nt":
        return str(home).swapcase()
    link = home.parent / "link-to-home"
    link.symlink_to(home, target_is_directory=True)
    return str(link)


HOME = lambda box: ["--home", str(box / "home")]  # noqa: E731

LINES = {
    "backup plan": lambda box: [*HOME(box), "backup"],
    "backup execute": lambda box: [*HOME(box), "backup", "--execute"],
    "backup dir absolute": lambda box: [
        *HOME(box),
        "backup",
        "--execute",
        "--backup-dir",
        str(box / "out" / "here"),
    ],
    "backup dir relative to cwd": lambda box: [
        *HOME(box),
        "backup",
        "--backup-dir",
        "rel",
        "--execute",
    ],
    "backup dir equals form": lambda box: [
        *HOME(box),
        "backup",
        f"--backup-dir={box / 'eq'}",
        "--execute",
    ],
    "home equals form": lambda box: [f"--home={box / 'home'}", "backup"],
    "relative home": lambda box: ["--home", "home", "backup"],
    "home spelled the way the file system would have it differently": lambda box: [
        "--home",
        _aliased(box / "home"),
        "backup",
        "--execute",
    ],
    "empty backup dir is the default": lambda box: [
        *HOME(box),
        "backup",
        "--backup-dir",
        "",
        "--execute",
    ],
    "restore-check of a backup": lambda box: [
        *HOME(box),
        "restore-check",
        "--backup-path",
        str(_the_backup(box)),
    ],
    "restore-check through a parent component": lambda box: [
        *HOME(box),
        "restore-check",
        "--backup-path",
        str(box / "a" / ".." / "nowhere"),
    ],
    "restore-check of nothing": lambda box: [
        *HOME(box),
        "restore-check",
        "--backup-path",
        str(box / "nowhere"),
    ],
    "restore dry run": lambda box: [*HOME(box), "restore", str(_the_backup(box))],
    "restore refused": lambda box: [*HOME(box), "restore", str(box / "nowhere")],
    "restore forced dry run": lambda box: [*HOME(box), "restore", str(box / "nowhere"), "--force"],
    "restore execute": lambda box: [*HOME(box), "restore", str(_the_backup(box)), "--execute"],
    "restore execute flags first": lambda box: [
        *HOME(box),
        "restore",
        "--execute",
        str(_the_backup(box)),
    ],
    "restore execute to a chosen directory": lambda box: [
        *HOME(box),
        "restore",
        str(_the_backup(box)),
        "--execute",
        "--backup-dir",
        str(box / "safe"),
    ],
    "restore forced from nothing": lambda box: [
        *HOME(box),
        "restore",
        str(box / "nowhere"),
        "--force",
        "--execute",
    ],
}
SETUPS = {
    "restore-check of a backup": _with_backup,
    "restore dry run": _with_backup,
    "restore execute": _backup_then_change_state,
    "restore execute flags first": _backup_then_change_state,
    "restore execute to a chosen directory": _backup_then_change_state,
}


@pytest.mark.parametrize("name", LINES)
def test_a_routed_command_answers_as_python_does(tmp_path, template, real_rs, name):
    py = compare(template, tmp_path, real_rs, LINES[name], SETUPS.get(name, lambda box: None))
    assert py.returncode == 0 and py.stdout, py.stderr.decode()


def test_a_failed_write_is_exit_one_with_nothing_on_stdout_as_python_raises(
    tmp_path, template, real_rs
):
    """The backup directory is a file: Python's mkdir raises (a traceback, exit 1, no stdout) and
    the port answers exit 1 with no stdout, having written nothing either."""

    def in_the_way(box: Path) -> None:
        (box / "in-the-way").write_text("a file")

    py = compare(
        template,
        tmp_path,
        real_rs,
        lambda box: [*HOME(box), "backup", "--execute", "--backup-dir", str(box / "in-the-way")],
        in_the_way,
    )
    assert py.returncode == 1 and py.stdout == b""


def _authority_a_directory(box: Path) -> None:
    db = box / "home" / "state" / "studio.db"
    db.unlink()
    db.mkdir()


def _sidecar_a_directory(box: Path) -> None:
    _with_backup(box)
    (box / "home" / "state" / "studio.db-wal").mkdir()


DECLINED = {
    "no --home (Python raises)": (lambda box: ["backup"], None),
    "empty --home (Python raises)": (lambda box: ["--home", "", "backup"], None),
    "--home after the command (argparse rejects it)": (
        lambda box: ["backup", "--home", str(box / "home")],
        None,
    ),
    "an abbreviation": (lambda box: [*HOME(box), "backup", "--exec"], None),
    "a repeated switch": (lambda box: [*HOME(box), "backup", "--execute", "--execute"], None),
    "an unknown flag": (lambda box: [*HOME(box), "backup", "--nope"], None),
    "a switch given a value": (lambda box: [*HOME(box), "backup", "--execute=1"], None),
    "a value that looks like a flag": (
        lambda box: [*HOME(box), "backup", "--backup-dir", "-x"],
        None,
    ),
    "a repeated --home (argparse keeps the last)": (
        lambda box: [*HOME(box), *HOME(box), "backup"],
        None,
    ),
    "-h": (lambda box: [*HOME(box), "backup", "-h"], None),
    "a stray positional": (lambda box: [*HOME(box), "backup", "extra"], None),
    "a missing value": (lambda box: [*HOME(box), "backup", "--backup-dir"], None),
    "restore-check without its required flag": (lambda box: [*HOME(box), "restore-check"], None),
    "restore without a backup": (lambda box: [*HOME(box), "restore"], None),
    "restore with two backups": (lambda box: [*HOME(box), "restore", str(box), str(box)], None),
    "a leading global flag": (lambda box: ["--debug", *HOME(box), "backup"], None),
    "an authority that is a directory (Python raises on --execute)": (
        lambda box: [*HOME(box), "backup", "--execute"],
        _authority_a_directory,
    ),
    "a sidecar that is a directory (Python raises mid-restore)": (
        lambda box: [*HOME(box), "restore", str(_the_backup(box)), "--execute"],
        _sidecar_a_directory,
    ),
}


#: The lines the router does not carry to Rust at all (so Rust is never asked).
NOT_CARRIED = {"a leading global flag", "a repeated --home (argparse keeps the last)"}


@pytest.mark.parametrize("name", DECLINED)
def test_a_line_only_python_answers_is_declined_untouched(tmp_path, template, real_rs, name):
    line, setup = DECLINED[name]
    # The router carries only `[--home H] <command>` to Rust; a line led by another global flag
    # never reaches it (and Rust would decline it if it did, which the direct call above proves).
    declined(
        template,
        tmp_path,
        real_rs,
        line,
        setup or (lambda box: None),
        asked=name not in NOT_CARRIED,
    )


def test_a_routed_command_through_the_launcher_runs_rust_and_prints_what_python_prints(
    tmp_path, template, real_rs
):
    box, snapshot = make_box(template, tmp_path, _with_backup)
    args = [*HOME(box), "restore", str(_the_backup(box))]
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    expected = _run_python(args, box)
    routed = subprocess.run(
        [sys.executable, str(DS_PY), *args],
        env=_env(box, DS_RS_BIN=str(wrapper)),
        capture_output=True,
        timeout=300,
        check=False,
        cwd=box,
    )
    assert len(log.read_text().splitlines()) == 1, "the launcher did not call the Rust binary"
    assert (routed.stdout, routed.returncode) == (expected.stdout, expected.returncode)


def test_which_impl_names_rust_for_these_commands_and_python_for_the_rest(real_rs, monkeypatch):
    monkeypatch.setenv("DS_RS_BIN", str(real_rs))
    monkeypatch.delenv("DS_FORCE_PYTHON", raising=False)
    for line in (
        ["backup"],
        ["--home", "h", "backup", "--execute"],
        ["restore-check", "--backup-path", "b"],
        ["--home", "h", "restore", "b", "--force", "--execute"],
    ):
        assert ds_route.resolve(line)["implementation"] == "rust", line
    for line in (["version"], ["--debug", "backup"], ["--source-root", "x", "restore", "b"]):
        assert ds_route.resolve(line)["implementation"] == "python", line


def test_a_changed_rust_answer_is_caught(tmp_path, template, real_rs):
    """Mutation check: a binary that prints one extra line must fail the comparison."""
    mutant, _log = recording_wrapper(tmp_path, real_rs, mutate=True)
    with pytest.raises(AssertionError):
        compare(template, tmp_path, mutant, LINES["backup plan"])
