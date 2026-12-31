"""security_events stores a finding's confidence, coverage and limitations (migration 161).

The read model carries the three honesty fields (test_finding_honesty_fields.py). These
tests pin the storage half that exists: the migration and the collector that reads the
columns, with the one rule that matters -- NULL is unknown, never high or complete. Nothing
in this repository writes a finding row, so there is no writer to test here.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import run_migrations
from core.findings.collect import from_security_events
from core.findings.model import CONFIDENCE_VALUES, COVERAGE_VALUES, decode_limitations

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = REPO_ROOT / "core" / "event_store" / "migrations"
FORWARD = MIGRATIONS / "161_finding_honesty_fields.sql"
REVERSE = MIGRATIONS / "rollback" / "161_finding_honesty_fields.sql"
COLUMNS = ("confidence", "coverage", "limitations")


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {r[1] for r in conn.execute("PRAGMA table_info(security_events)")}


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------


def test_the_migration_applies_on_an_empty_database():
    conn = sqlite3.connect(":memory:")
    assert run_migrations(conn) >= 161
    assert set(COLUMNS) <= _columns(conn)
    conn.close()


def test_the_migration_applies_on_a_database_at_the_previous_schema():
    """A database at 160 with an old finding row upgrades; the old row is unknown."""
    conn = sqlite3.connect(":memory:")
    assert run_migrations(conn, target_version=160) == 160
    assert not set(COLUMNS) & _columns(conn)
    conn.execute(
        "INSERT INTO security_events (event_id, event_kind, severity, title)"
        " VALUES ('old', 'finding.recorded', 'high', 'before 161')"
    )
    conn.commit()
    assert run_migrations(conn) >= 161
    assert set(COLUMNS) <= _columns(conn)
    stored = conn.execute(
        "SELECT confidence, coverage, limitations FROM security_events WHERE event_id = 'old'"
    ).fetchone()
    assert tuple(stored) == (None, None, None), "an old row must read unknown, not backfilled"
    conn.close()


def test_the_columns_are_nullable_with_no_default():
    conn = sqlite3.connect(":memory:")
    run_migrations(conn)
    info = {r[1]: r for r in conn.execute("PRAGMA table_info(security_events)")}
    for name in COLUMNS:
        assert info[name][3] == 0, f"{name} must be nullable"
        assert info[name][4] is None, f"{name} must have no default: a default is a claim"
    conn.close()


def test_the_check_vocabulary_matches_the_read_model():
    """The CHECK mirrors CONFIDENCE_VALUES / COVERAGE_VALUES; the two may not drift."""
    sql = FORWARD.read_text(encoding="utf-8")

    def vocab(column: str) -> tuple[str, ...]:
        match = re.search(rf"{column} IN \(([^)]*)\)", sql)
        assert match, column
        return tuple(re.findall(r"'([^']+)'", match.group(1)))

    assert vocab("confidence") == CONFIDENCE_VALUES
    assert vocab("coverage") == COVERAGE_VALUES


@pytest.mark.parametrize(
    "column,value",
    [("confidence", "certain"), ("coverage", "all"), ("limitations", "not json {")],
)
def test_the_database_refuses_an_off_vocabulary_value(column, value):
    conn = sqlite3.connect(":memory:")
    run_migrations(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            f"INSERT INTO security_events (event_id, event_kind, {column})"
            " VALUES ('x', 'finding.recorded', ?)",
            (value,),
        )
    conn.close()


def test_the_rollback_drops_exactly_the_three_columns_and_no_row():
    conn = sqlite3.connect(":memory:")
    run_migrations(conn)
    conn.execute(
        "INSERT INTO security_events (event_id, event_kind, severity, coverage)"
        " VALUES ('keep', 'finding.recorded', 'low', 'partial')"
    )
    before = _columns(conn)
    conn.executescript(REVERSE.read_text(encoding="utf-8"))
    assert _columns(conn) == before - set(COLUMNS)
    assert conn.execute("SELECT COUNT(*) FROM security_events").fetchone()[0] == 1
    # The security summary view selects from the table and must still resolve.
    conn.execute("SELECT * FROM vw_security_summary").fetchall()
    conn.close()


def test_none_recorded_is_distinct_from_not_recorded():
    assert decode_limitations("[]") == ()
    assert decode_limitations(None) is None


@pytest.mark.parametrize("stored", ["not json", "{}", '"a string"', "3", b"\xff"])
def test_decode_limitations_of_garbage_is_not_recorded(stored):
    assert decode_limitations(stored) is None


def test_the_collector_reads_a_database_without_the_columns(tmp_path: Path):
    """A database that predates 161 (or never applied it) reads unknown, not an error."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE security_events (event_id TEXT, event_kind TEXT, project_id TEXT,"
        " file_path TEXT, line_number INTEGER, severity TEXT, title TEXT, body TEXT,"
        " created_at TEXT)"
    )
    conn.execute(
        "INSERT INTO security_events VALUES ('e','finding.recorded','p','a',1,'high','t','b','t')"
    )
    conn.commit()
    conn.close()
    (f,) = from_security_events(path)
    assert (f.confidence, f.coverage, f.limitations) == ("unknown", "unknown", None)


def test_the_collector_treats_a_corrupt_limitations_cell_as_not_recorded(tmp_path: Path):
    path = tmp_path / "odd.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE security_events (event_id TEXT, event_kind TEXT, severity TEXT,"
        " title TEXT, confidence TEXT, coverage TEXT, limitations TEXT)"
    )
    conn.execute(
        "INSERT INTO security_events VALUES ('e','finding.recorded','high','t','sure','all','{bad')"
    )
    conn.commit()
    conn.close()
    (f,) = from_security_events(path)
    assert (f.confidence, f.coverage, f.limitations) == ("unknown", "unknown", None)


# ---------------------------------------------------------------------------
# limitations is a JSON array at the SQL level
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ['"a string"', '{"a": 1}', "3", "null", "true"])
def test_the_database_refuses_limitations_that_is_not_a_json_array(value):
    conn = sqlite3.connect(":memory:")
    run_migrations(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO security_events (event_id, event_kind, limitations)"
            " VALUES ('x', 'finding.recorded', ?)",
            (value,),
        )
    conn.close()


@pytest.mark.parametrize("value", ["[]", '["a"]', '["a", "b"]'])
def test_the_database_accepts_a_json_array_of_limitations(value):
    conn = sqlite3.connect(":memory:")
    run_migrations(conn)
    conn.execute(
        "INSERT INTO security_events (event_id, event_kind, limitations)"
        " VALUES ('x', 'finding.recorded', ?)",
        (value,),
    )
    conn.close()


def test_items_being_strings_is_not_enforceable_in_sql_so_the_reader_is_tolerant(tmp_path):
    """SQLite forbids a subquery in a CHECK, so json_each cannot check the items. [1, 2]
    therefore passes the CHECK, and the reader coerces rather than fails."""
    conn = sqlite3.connect(":memory:")
    run_migrations(conn)
    with pytest.raises(sqlite3.OperationalError, match="subqueries prohibited"):
        conn.execute("CREATE TABLE t (x TEXT CHECK (EXISTS (SELECT 1 FROM json_each(x))))")
    conn.execute(
        "INSERT INTO security_events (event_id, event_kind, severity, title, limitations)"
        " VALUES ('x', 'finding.recorded', 'low', 't', '[1, 2]')"
    )
    conn.commit()
    path = tmp_path / "n.db"
    disk = sqlite3.connect(path)
    conn.backup(disk)
    disk.close()
    conn.close()
    (f,) = from_security_events(path)
    assert f.limitations == ("1", "2")


def test_a_pathologically_deep_stored_limitations_cell_is_not_recorded():
    assert decode_limitations("[" * 100000 + "]" * 100000) is None


@pytest.mark.parametrize("cell", [b"[]", bytearray(b"[]"), memoryview(b"[]").tobytes()])
def test_a_blob_cell_holding_an_empty_array_reads_as_none_exist(cell):
    """A BLOB cell is bytes, not str. It must decode, not fall through to "not recorded"."""
    assert decode_limitations(cell) == ()


def test_a_blob_cell_holding_strings_reads_them():
    assert decode_limitations(b'["a", "b"]') == ("a", "b")
    assert decode_limitations(bytearray(b'["a"]')) == ("a",)


@pytest.mark.parametrize("cell", [b"junk", b"\xff\xfe", bytearray(b"{"), b"", b'"s"', b"{}"])
def test_a_blob_cell_of_junk_is_not_recorded(cell):
    assert decode_limitations(cell) is None


def test_the_collector_reads_a_blob_limitations_cell(tmp_path):
    path = tmp_path / "blob.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE security_events (event_id TEXT, event_kind TEXT, severity TEXT,"
        " title TEXT, limitations BLOB)"
    )
    conn.execute(
        "INSERT INTO security_events VALUES ('e','finding.recorded','high','t', ?)", (b"[]",)
    )
    conn.commit()
    conn.close()
    (f,) = from_security_events(path)
    assert f.limitations == ()
