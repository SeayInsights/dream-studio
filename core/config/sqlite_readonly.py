"""A read-only SQLite open, with the URI built so any path survives it.

Two separate concerns live here, and they are kept apart.

ESCAPING. ``sqlite3.connect("file:{path}?mode=ro", uri=True)`` treats a ``#`` in the path as
the start of a fragment and ``%41`` as the letter ``A``: in a home named ``h#sh`` it opens a
different, empty database, and in ``p%41`` it cannot open at all. The URI is therefore always
made by ``Path.as_uri()``. A UNC path (``\\\\host\\share\\...``) has no ``as_uri()`` form
SQLite accepts, so it is written ``file:////host/share/...`` (the same quoted path with the
authority folded into the path); that is the one spelling SQLite resolves on Windows.

CONCURRENCY. The default is a plain ``mode=ro`` open. It reads the WAL and the shared-memory
index like any reader, so it is correct while another process writes, and it is the open every
caller gets unless it asks otherwise. Its cost: on a WAL-mode database it creates the ``-wal``
and ``-shm`` sidecars if they are absent, and a read-only connection cannot remove them when
it closes, so opening a cleanly closed authority leaves two new files beside it.

``leave_no_trace=True`` is for the callers that must not do that (``ds doctor``,
``self-install --dry-run``, schema probes: a "read-only" report that changes the operator's
state directory is wrong). It opens ``immutable=1`` -- no locking, no sidecars -- but ONLY when
nothing can be writing: there is no ``-wal`` with content and no ``-shm`` at all. A live
writer always has the ``-shm`` (even right after a ``TRUNCATE`` checkpoint has emptied the
``-wal``), and then the open falls back to ``mode=ro``. This is not a proof of safety, and
it is not claimed to be one: a writer that opens the database between the check and the read
can still hand an immutable reader pages that change under it, which SQLite reports as
"database disk image is malformed". It was measured to do so 7 times in about 6,000 reads
when the check looked at the ``-wal`` alone; with the ``-shm`` check the same hammering gives
none. Use it only for a report read once, never for a gate whose answer is acted on.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path


def connect_read_only(
    db_path: str | Path, *, timeout: float = 30.0, leave_no_trace: bool = False
) -> sqlite3.Connection:
    """Open *db_path* (which must exist) read-only.

    See the module docstring for ``leave_no_trace`` and what each choice costs.
    """
    db_path = Path(db_path)
    resolved = db_path.resolve()
    uri = resolved.as_uri()
    if str(resolved).startswith("\\\\") and not str(resolved).startswith("\\\\?\\"):
        # A UNC path: file://host/share/x -> file:////host/share/x, the form SQLite opens.
        uri = uri.replace("//", "////", 1)
    flags = "mode=ro"
    if leave_no_trace:
        wal = Path(f"{db_path}-wal")
        shm = Path(f"{db_path}-shm")
        has_wal_content = wal.is_file() and wal.stat().st_size > 0
        if not has_wal_content and not shm.exists():
            flags = "mode=ro&immutable=1"
    return sqlite3.connect(f"{uri}?{flags}", uri=True, timeout=timeout)
