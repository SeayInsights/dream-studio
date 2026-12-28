"""Copy-on-write copy of a git object store, the optional fast path of ``isolation.create_run_workspace``.

``git clone --no-hardlinks`` copies every object byte by byte. On a file system with reflinks (btrfs, XFS with
``reflink=1``, APFS) the same independent copy can be made without moving the data: each file in the copy is a new
inode whose blocks are shared with the original until either side writes, and a write to one never shows in the other.
That is the property the run's isolation needs and the only one this module provides; it is a hardlink's speed with a
copy's semantics.

WHAT STAYS TRUE, and is checked here rather than assumed. The copy must be made of plain files and directories (a
symlink in an object store is a path out of it, so the whole copy is refused), and afterwards no file in it may share an
inode with the original (``assert_unshared``): a file system that answered a "reflink" with a hardlink would hand the
provider a write path into the target's objects, so that is an error, not a slow success. Any failure raises
``CowUnavailable`` and the caller falls back to the ordinary clone, which is why this path can be optional.

SUPPORT. Linux (``FICLONE``) is implemented and was exercised on XFS and btrfs loop mounts (the
``DS_REFLINK_TEST_DIR`` test in tests/unit/test_verified_run_isolation.py). macOS (``cp -c``, which calls
``clonefile``) is implemented from its documentation and has not been run. Windows (ReFS and Dev Drive block cloning)
is not implemented: it reports ``CowUnavailable`` and the ordinary clone is used.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

# <linux/fs.h>: _IOW(0x94, 9, int)
_FICLONE = 0x40049409


class CowUnavailable(Exception):
    """A copy-on-write copy could not be made safely; the ordinary clone must be used."""


def _plain_entries(src: Path) -> list[tuple[Path, bool]]:
    """(relative path, is_dir) for everything under ``src``; refuses any entry that is not a plain file or folder."""
    found: list[tuple[Path, bool]] = []
    for root, dirs, files in os.walk(src, followlinks=False):
        for name in [*dirs, *files]:
            full = Path(root, name)
            mode = os.lstat(full).st_mode
            if stat.S_ISLNK(mode):
                raise CowUnavailable(f"{full} is a link; a copy-on-write copy of it is refused")
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise CowUnavailable(f"{full} is not a plain file or folder")
            found.append((full.relative_to(src), stat.S_ISDIR(mode)))
    return found


def _ficlone(src: Path, dst: Path) -> None:
    import fcntl  # POSIX only

    try:
        with open(src, "rb") as source, open(dst, "xb") as target:
            fcntl.ioctl(target.fileno(), _FICLONE, source.fileno())
    except (
        OSError
    ) as exc:  # EOPNOTSUPP, EXDEV, EINVAL, ENOTTY: this file system cannot reflink these two paths
        raise CowUnavailable(f"reflink of {src.name} failed: {exc}") from exc
    shutil.copymode(src, dst)


def reflink_tree(src: Path, dst: Path) -> None:
    """Copy-on-write copy the files of ``src`` into the existing folder ``dst``.

    Raises ``CowUnavailable`` for anything that is not a clean reflink copy; ``dst`` may then hold part of it.
    """
    src, dst = Path(src), Path(dst)
    if sys.platform == "win32":
        raise CowUnavailable(
            "copy-on-write copies are not implemented for Windows (ReFS, Dev Drive)"
        )
    entries = _plain_entries(src)
    if sys.platform == "darwin":
        done = subprocess.run(
            ["cp", "-c", "-R", f"{src}/.", str(dst)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if done.returncode != 0:
            raise CowUnavailable(f"cp -c failed: {done.stderr.strip()}")
        return
    if not sys.platform.startswith("linux"):
        raise CowUnavailable(f"copy-on-write copies are not implemented for {sys.platform}")
    for rel, is_dir in entries:
        if is_dir:
            (dst / rel).mkdir(exist_ok=True)
    for rel, is_dir in entries:
        if not is_dir:
            _ficlone(src / rel, dst / rel)


def assert_unshared(src: Path, dst: Path) -> None:
    """Raise ``CowUnavailable`` unless every file under ``dst`` is its own inode, apart from ``src``'s.

    A hardlink, a symlink, or a file the original does not have would each be a way for what runs in ``dst`` to reach
    ``src`` or to hold something Studio did not copy.
    """
    for rel, is_dir in _plain_entries(dst):
        if is_dir:
            continue
        original = Path(src, rel)
        copy = os.lstat(Path(dst, rel))
        if not original.exists():
            raise CowUnavailable(f"{rel} is in the copy and not in the original")
        if copy.st_nlink > 1:
            raise CowUnavailable(f"{rel} has {copy.st_nlink} hard links")
        before = os.lstat(original)
        if (copy.st_dev, copy.st_ino) == (before.st_dev, before.st_ino):
            raise CowUnavailable(f"{rel} is the same file as the original, not a copy of it")
