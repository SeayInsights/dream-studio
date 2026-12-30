"""``connect_read_only``: which flags it opens with, and that a reader never errors.

Two mutants each passed the 116 tests that used the helper before this file: an open that is
always ``immutable=1`` and one that never is. A WAL database with committed rows still in the
``-wal`` reads empty when immutable; a clean database read by a plain ``mode=ro`` open grows a
``-wal`` and a ``-shm``. Each test below is named for the mutant it kills.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from core.config import sqlite_readonly
from core.config.sqlite_readonly import connect_read_only


def _wal_db(path: Path, rows: int = 3, *, close: bool = True) -> sqlite3.Connection | None:
    """A WAL database holding *rows* rows. Closed (checkpointed, sidecars removed) or left open."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(rows)])
    conn.commit()
    if close:
        conn.close()
        return None
    return conn


def _sidecars(path: Path) -> list[str]:
    return sorted(p.name for p in path.parent.iterdir() if p.name.startswith(path.name + "-"))


@pytest.fixture
def opened_uris(monkeypatch):
    """The URIs the helper hands to sqlite3.connect, so the flag choice is observable."""
    seen: list[str] = []
    real = sqlite3.connect

    def spy(database, *args, **kwargs):
        seen.append(database)
        return real(database, *args, **kwargs)

    monkeypatch.setattr(sqlite_readonly.sqlite3, "connect", spy)
    return seen


def test_a_wal_with_committed_rows_is_read_in_full_by_both_opens(tmp_path) -> None:
    """Kills: always-immutable. Rows committed but not checkpointed live only in the -wal."""
    db = tmp_path / "s.db"
    writer = _wal_db(db, rows=0, close=False)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(5)])
    writer.commit()
    assert (tmp_path / "s.db-wal").stat().st_size > 0
    try:
        for kwargs in ({}, {"leave_no_trace": True}):
            conn = connect_read_only(db, **kwargs)
            try:
                assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 5, kwargs
            finally:
                conn.close()
    finally:
        writer.close()


def test_leave_no_trace_creates_no_file_and_the_default_does(tmp_path) -> None:
    """Kills: never-immutable. A report that must not touch the state directory says so."""
    db = tmp_path / "s.db"
    _wal_db(db)
    assert _sidecars(db) == []

    conn = connect_read_only(db, leave_no_trace=True)
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 3
    conn.close()
    assert _sidecars(db) == []

    # The stated cost of the default: a plain read-only open of a WAL database makes the sidecars.
    conn = connect_read_only(db)
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 3
    conn.close()
    assert _sidecars(db) == ["s.db-shm", "s.db-wal"]


@pytest.mark.parametrize(
    "setup, immutable",
    [
        ("nothing", True),
        ("empty_wal", True),
        ("wal_with_content", False),
        ("shm_only", False),
    ],
)
def test_leave_no_trace_is_immutable_only_when_nothing_can_be_writing(
    tmp_path, opened_uris, setup, immutable
) -> None:
    """Kills: treating an empty -wal as content, and ignoring a live writer's -shm.

    A writer that has just TRUNCATE-checkpointed leaves an empty -wal and a present -shm; that
    database is live and must not be read immutable.
    """
    db = tmp_path / "s.db"
    _wal_db(db)
    if setup == "empty_wal":
        (tmp_path / "s.db-wal").write_bytes(b"")
    elif setup == "wal_with_content":
        (tmp_path / "s.db-wal").write_bytes(b"x" * 32)
    elif setup == "shm_only":
        (tmp_path / "s.db-shm").write_bytes(b"")

    try:
        conn = connect_read_only(db, leave_no_trace=True)
        conn.close()
    except sqlite3.DatabaseError:
        pass  # a fabricated WAL is not a real one; only the flag choice is under test
    assert ("immutable=1" in opened_uris[-1]) is immutable, opened_uris[-1]


def test_the_default_is_never_immutable(tmp_path, opened_uris) -> None:
    """Kills: a default that silently became a snapshot read."""
    db = tmp_path / "s.db"
    _wal_db(db)
    connect_read_only(db).close()
    assert "immutable" not in opened_uris[-1]


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX dir modes")
def test_leave_no_trace_reads_a_database_in_a_read_only_directory(tmp_path) -> None:
    """The reason the flag exists: no sidecar can be made there, and none is needed."""
    home = tmp_path / "ro"
    home.mkdir()
    db = home / "s.db"
    _wal_db(db)
    home.chmod(0o500)
    try:
        conn = connect_read_only(db, leave_no_trace=True)
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 3
        conn.close()
    finally:
        home.chmod(0o700)


@pytest.mark.parametrize("leave_no_trace", [False, True])
def test_a_reader_never_errors_against_a_writer_that_checkpoints_after_every_commit(
    tmp_path, leave_no_trace
) -> None:
    """Measured failure: an immutable open of a live database raised 'database disk image is
    malformed' 7 times in about 6,000 reads against a writer that TRUNCATE-checkpoints after
    each commit. Neither open may raise, and each must see a growing, consistent row count."""
    db = tmp_path / "s.db"
    _wal_db(db, rows=1)  # journal_mode=WAL is persistent in the file
    writer = sqlite3.connect(db, check_same_thread=False)
    stop = threading.Event()
    failures: list[BaseException] = []

    def write() -> None:
        try:
            n = 1
            while not stop.is_set():
                writer.execute("INSERT INTO t VALUES (?)", (n,))
                writer.commit()
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                n += 1
        except BaseException as exc:  # noqa: BLE001 - reported through the assertion below
            failures.append(exc)

    thread = threading.Thread(target=write, daemon=True)
    thread.start()
    errors: list[str] = []
    last = 0
    try:
        for _ in range(2500):
            try:
                conn = connect_read_only(db, timeout=10.0, leave_no_trace=leave_no_trace)
                try:
                    count = conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                continue
            assert count >= last, "a read went backwards"
            last = count
    finally:
        stop.set()
        thread.join(timeout=10)
        writer.close()
    assert not failures, failures
    assert not errors, f"{len(errors)} failed reads, first: {errors[0]}"
    assert last > 1, "the writer never ran, so nothing was hammered"


@pytest.mark.skipif(sys.platform != "win32", reason="UNC paths are a Windows form")
def test_a_unc_path_to_the_database_is_opened(tmp_path) -> None:
    """``\\\\localhost\\C$\\...`` opened with the old raw form and failed with a plain as_uri().

    It is supported: the URI is written ``file:////host/share/...``. Skipped where the
    administrative share is not reachable.
    """
    db = tmp_path / "u#nc" / "s.db"
    db.parent.mkdir()
    _wal_db(db)
    drive, rest = os.path.splitdrive(str(db))
    unc = Path("//localhost/" + drive[0] + "$" + rest.replace("\\", "/"))
    if not unc.exists():
        pytest.skip("the administrative share is not reachable")
    for kwargs in ({}, {"leave_no_trace": True}):
        conn = connect_read_only(unc, **kwargs)
        try:
            assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 3
        finally:
            conn.close()
