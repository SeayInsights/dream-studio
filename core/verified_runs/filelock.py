"""One process at a time for a file, held by the operating system.

The lock is a byte range of an open file (``flock`` on POSIX, ``msvcrt.locking`` on Windows). It is released when the
holder closes the file or dies, and it cannot be taken from a holder that is still running. An earlier version made the
lock by creating a file and called one older than a minute dead, so a command that simply took longer than that lost
its lock to the next one and the two ran together.

The lock file is never deleted: removing a file another process has open and is waiting on would let a third process
create a new one, and the two would hold "the" lock at once.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

if os.name == "nt":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            taken = True
        except OSError:
            taken = False  # another process holds the byte
        return taken

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            taken = True
        except BlockingIOError:
            taken = False  # another process holds the file
        return taken

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def exclusive(lock: Path, wait_s: float, refuse: Callable[[str], Exception]) -> Iterator[None]:
    """Hold ``lock`` exclusively, waiting up to ``wait_s`` seconds for its holder.

    ``refuse`` builds the exception raised when the lock stays held or cannot be made, from a sentence saying which.
    """
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
    except PermissionError as exc:
        if not lock.exists() and not os.access(lock.parent, os.W_OK):
            raise refuse(
                f"cannot create {lock}: this account may not write to {lock.parent}"
            ) from None
        raise refuse(f"cannot open {lock}: {exc}") from None
    except OSError as exc:
        raise refuse(f"cannot open {lock}: {exc}") from None
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                held = _try_lock(fd)
            except OSError as exc:
                raise refuse(f"cannot lock {lock}: {exc}") from None
            if held:
                break
            if time.monotonic() > deadline:
                raise refuse(f"{lock} is held by another process that is still running")
            time.sleep(0.05)
        try:
            yield
        finally:
            _unlock(
                fd
            )  # Windows asks for an explicit unlock; closing the file below would release it late
    finally:
        os.close(fd)
