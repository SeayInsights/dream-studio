"""The read-only query commands the `ds` launcher hands to Rust, run through both implementations.

Machine-specific, like `test_ds_rust_routing.py` (marked install_check, never collected by
default, FAILS when `DS_RS_BIN` is not set):

    DS_RS_BIN=rust/target/debug/ds-rs py -m pytest -m install_check tests/install_checks/test_ds_rust_query_routing.py

One authority, migrated by Python and seeded with `rust/ds-queries/tests/seed.sql` (unicode,
NULLs, long text, ties in every ordering), is copied to a second home. Each command line runs
in Python (`DS_FORCE_PYTHON=1`) on one and through `ds-rs ds` on the other: standard output
(byte for byte, line endings included), the exit code and standard error must be equal, and the
Rust run must leave the authority file untouched. A line Rust declines (exit 78, nothing
printed) is listed with the reason, and the router then lets Python answer it.
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from interfaces.cli import ds_route
from tests.install_checks.test_ds_rust_routing import (
    REPO_ROOT,
    _ds,
    _env,
    _real_binary,
    recording_wrapper,
)

pytestmark = pytest.mark.install_check


@pytest.fixture
def real_rs() -> Path:
    return _real_binary()


SEEDS = [
    REPO_ROOT / "rust" / "ds-queries" / "tests" / "seed.sql",
    REPO_ROOT / "rust" / "ds-queries" / "tests" / "seed_projects.sql",
]
RELEASED = REPO_ROOT / "core" / "event_store" / "migrations" / ".released_version"

P1 = "11111111-1111-4111-8111-111111111111"
WO = "00000001-0000-4000-8000-0000000000{:02d}".format
P2 = "22222222-2222-4222-8222-222222222222"
P7 = "77777777-7777-4777-8777-777777777777"
P8 = "88888888-8888-4888-8888-888888888888"
PA = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
PB = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
NOPE = "00000000-dead-4000-8000-000000000000"

#: Command lines (after `--home H`) Rust answers, and that must equal Python's answer.
ANSWERED = [
    ["work-order", "list"],
    ["work-order", "list", "--project", P1],
    ["work-order", "list", "--status", "created"],
    ["work-order", "list", "--project", P1, "--status", "created"],
    ["work-order", "list", "--status", "created", "--project", P1],
    ["work-order", "list", "--status=closed"],
    ["work-order", "list", "--project=" + P1],
    ["work-order", "list", "--project", NOPE],
    ["work-order", "list", "--status", ""],
    ["work-order", "list", "--project="],
    ["work-order", "list", "--project", "22222222-2222-4222-8222-222222222222"],
    *(["work-order", "tasks", WO(n)] for n in (1, 2, 3, 8, 11)),
    *(["work-order", "tasks", WO(n), "-v"] for n in (1, 2, 3, 8, 11)),
    ["work-order", "tasks", "--verbose", WO(1)],
    ["work-order", "tasks", NOPE],
    ["work-order", "tasks", NOPE, "--verbose"],
    ["work-order", "tasks", ""],
    *(["work-order", "show", WO(n)] for n in (1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12)),
    ["work-order", "show", NOPE],
    ["task", "list", WO(1)],
    ["task", "list", WO(8), "--verbose"],
    ["task", "list", WO(8), "-v"],
    ["task", "list", NOPE],
    ["project", "list"],
    ["project", "list", "--status", "paused"],
    ["project", "list", "--status=all", "--include-deleted"],
    ["project", "list", "--status", ""],
    *(["project", "status", p] for p in (P1, P2, P7, NOPE)),
    *(["project", "next", p] for p in (P1, P2, P7, P8, PA, PB, NOPE)),
    *(["milestone", "list", p] for p in (P1, P7, NOPE)),
    ["client", "list"],
    ["client", "list", "--include-archived"],
    *(["client", "show", c] for c in ("zoe-co", "old-co", "same-a", "seayinsights", NOPE)),
    ["profile", "list"],
    ["profile", "show"],
    *(["design-brief", "show", p] for p in (P1, P2, P7, "44444444-4444-4444-8444-444444444444")),
    ["design-brief", "show", "caf\u00e9 \U0001f600"],
]

#: The query words the end-to-end and mutation checks below sample from.
READS = {("work-order", "show"), ("project", "next"), ("client", "show"), ("profile", "show")}

#: Command lines Rust must decline (exit 78, no output) because only Python answers them
#: identically, with what Python does.
DECLINED = {
    "a work order whose amendment event is a JSON list (Python raises)": [
        "work-order",
        "show",
        WO(10),
    ],
    "an option abbreviation": ["work-order", "list", "--proj", P1],
    "a repeated option": ["work-order", "list", "--status", "created", "--status", "closed"],
    "an option with no value": ["work-order", "list", "--status"],
    "a value that begins with a dash": ["work-order", "list", "--status", "-x"],
    "an operand where there is none": ["work-order", "list", WO(1)],
    "no operand": ["work-order", "tasks"],
    "two operands": ["work-order", "tasks", WO(1), WO(2)],
    "show --graph": ["work-order", "show", "--graph"],
    "show with the graph options": ["work-order", "show", WO(1), "--project", P1],
    "show with no id": ["work-order", "show"],
    "a bundled short flag": ["work-order", "tasks", WO(1), "-vv"],
    "--home after the command (Python exits 2)": ["work-order", "list", "--home", "x"],
    "the double dash": ["work-order", "tasks", "--", WO(1)],
    "project list by client": ["project", "list", "--client", "zoe-co"],
    "project list grouped by client": ["project", "list", "--by-client"],
    "an abbreviated flag on project list": ["project", "list", "--stat", "paused"],
    "a switch given a value": ["project", "list", "--include-deleted=1"],
    "project status with no id": ["project", "status"],
    "two project ids": ["project", "next", P1, P2],
    "milestone list with no project": ["milestone", "list"],
    "an abbreviated client flag": ["client", "list", "--include-archive"],
    "client show with no id": ["client", "show"],
    "an operand on profile list": ["profile", "list", "extra"],
    "--home after profile show (Python exits 2)": ["profile", "show", "--home", "x"],
    "design-brief show with no id": ["design-brief", "show"],
}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build(root: Path) -> tuple[Path, Path]:
    """Two homes holding the same migrated, seeded authority."""
    py = root / "py"
    (py / "userprofile").mkdir(parents=True)
    # `migrate init` stops at `.released_version`; the seed needs the newest tables too.
    done = _ds(
        ["--home", str(py), "migrate", "init"],
        py,
        DS_FORCE_PYTHON="1",
        DREAM_STUDIO_APPLY_UNRELEASED="1",
    )
    assert done.returncode == 0, done.stderr.decode()
    conn = sqlite3.connect(py / "state" / "studio.db")
    for seed in SEEDS:
        conn.executescript(seed.read_text(encoding="utf-8"))
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    rs = root / "rs"
    shutil.copytree(py, rs)
    return py, rs


@pytest.fixture(scope="module")
def homes(tmp_path_factory):
    return _build(tmp_path_factory.mktemp("queries"))


def _rust(args: list[str], home: Path, binary: Path, **extra: str):
    return subprocess.run(
        [str(binary), "ds", *args],
        env=_env(home, **extra),
        capture_output=True,
        timeout=300,
        check=False,
    )


def _line(home: Path, words: list[str]) -> list[str]:
    return ["--home", str(home), *words]


@pytest.mark.parametrize("words", ANSWERED, ids=" ".join)
def test_a_query_answers_as_python_does(homes, real_rs, words):
    py, rs = homes
    before = _sha(rs / "state" / "studio.db")
    expected = _ds(_line(py, words), py, DS_FORCE_PYTHON="1")
    got = _rust(_line(rs, words), rs, real_rs)
    assert got.returncode != ds_route.NOT_ROUTED, got.stderr.decode()
    assert got.stdout == expected.stdout, (got.stdout, expected.stdout)
    assert got.returncode == expected.returncode
    assert got.stderr == expected.stderr
    assert _sha(rs / "state" / "studio.db") == before, "a read changed the authority file"


@pytest.mark.parametrize("why", DECLINED)
def test_a_line_only_python_answers_is_declined_before_anything_is_read(homes, real_rs, why):
    py, rs = homes
    words = DECLINED[why]
    got = _rust(_line(rs, words), rs, real_rs)
    assert (got.returncode, got.stdout) == (ds_route.NOT_ROUTED, b""), why
    # The router says the same without starting anything.
    resolved = ds_route.resolve(_line(rs, words))
    assert resolved["implementation"] in {"python", "rust"}


@pytest.mark.parametrize(
    "words",
    [w for w in ANSWERED if w[1] in {"list", "tasks", "show"}][::9]
    + [w for w in ANSWERED if tuple(w[:2]) in READS][::7],
    ids=" ".join,
)
def test_a_routed_query_through_ds_py_runs_rust_and_prints_what_python_prints(
    homes, tmp_path, real_rs, words
):
    py, rs = homes
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    expected = _ds(_line(py, words), py, DS_FORCE_PYTHON="1")
    routed = _ds(_line(rs, words), rs, DS_RS_BIN=str(wrapper))
    assert len(log.read_text().splitlines()) == 1, "ds.py did not call the Rust binary"
    assert (routed.stdout, routed.returncode) == (expected.stdout, expected.returncode)


def test_a_declined_query_runs_python_through_ds_py(homes, tmp_path, real_rs):
    py, rs = homes
    words = DECLINED["a work order whose amendment event is a JSON list (Python raises)"]
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    expected = _ds(_line(py, words), py, DS_FORCE_PYTHON="1")
    routed = _ds(_line(rs, words), rs, DS_RS_BIN=str(wrapper))
    assert log.exists(), "Rust was asked first"
    assert (routed.stdout, routed.returncode) == (expected.stdout, expected.returncode)
    assert expected.returncode == 1 and b"AttributeError" in expected.stderr


def test_the_routed_list_is_the_one_the_binary_prints(real_rs):
    listed = subprocess.run(
        [str(real_rs), "ds", "--routes"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout
    import json

    assert {tuple(r) for r in json.loads(listed)} == set(ds_route.ROUTED)


# --- a database Python would migrate, refuse or not have ------------------------------------


def _copy_home(homes, root: Path, name: str) -> tuple[Path, Path]:
    py, _ = homes
    a, b = root / f"{name}-py", root / f"{name}-rs"
    shutil.copytree(py, a)
    shutil.copytree(py, b)
    return a, b


def _edit(home: Path, sql: str) -> None:
    conn = sqlite3.connect(home / "state" / "studio.db")
    conn.executescript(sql)
    conn.commit()
    conn.close()


LIST = ["work-order", "list"]


def test_a_database_behind_by_a_released_migration_is_left_to_python(homes, tmp_path, real_rs):
    """Python's open applies a released migration before it reads; Rust must not answer."""
    released = int(RELEASED.read_text(encoding="utf-8").strip())
    _, rs = _copy_home(homes, tmp_path, "behind")
    _edit(rs, f"DELETE FROM _schema_version WHERE version >= {released};")
    got = _rust(_line(rs, LIST), rs, real_rs)
    assert (got.returncode, got.stdout) == (ds_route.NOT_ROUTED, b"")


def test_a_database_newer_than_the_code_is_left_to_python(homes, tmp_path, real_rs):
    _, rs = _copy_home(homes, tmp_path, "newer")
    _edit(rs, "INSERT INTO _schema_version (version, applied_at) VALUES (99999, 'x');")
    got = _rust(_line(rs, LIST), rs, real_rs)
    assert (got.returncode, got.stdout) == (ds_route.NOT_ROUTED, b"")


def test_pending_unreleased_migrations_are_skipped_by_python_and_by_rust(homes, tmp_path, real_rs):
    """Behind only by migrations above `.released_version`, Python warns and reads as is."""
    released = int(RELEASED.read_text(encoding="utf-8").strip())
    latest = max(
        int(p.name.split("_", 1)[0])
        for p in (REPO_ROOT / "core" / "event_store" / "migrations").glob("[0-9]*.sql")
    )
    if released >= latest:
        pytest.skip("nothing above the released version in this checkout")
    py, rs = _copy_home(homes, tmp_path, "unreleased")
    for home in (py, rs):
        _edit(home, f"DELETE FROM _schema_version WHERE version > {released};")
    expected = _ds(_line(py, LIST), py, DS_FORCE_PYTHON="1")
    got = _rust(_line(rs, LIST), rs, real_rs)
    assert expected.returncode == 0 and expected.stdout
    assert (got.returncode, got.stdout) == (expected.returncode, expected.stdout)
    # ...and with the operator's opt-in Python applies them, so Rust steps aside.
    opted = _rust(_line(rs, LIST), rs, real_rs, DREAM_STUDIO_APPLY_UNRELEASED="1")
    assert (opted.returncode, opted.stdout) == (ds_route.NOT_ROUTED, b"")


def test_a_home_with_no_authority_or_an_empty_one_is_left_to_python(tmp_path, real_rs):
    bare = tmp_path / "bare"
    (bare / "userprofile").mkdir(parents=True)
    got = _rust(_line(bare, LIST), bare, real_rs)
    assert (got.returncode, got.stdout) == (ds_route.NOT_ROUTED, b"")
    (bare / "state").mkdir()
    (bare / "state" / "studio.db").write_bytes(b"")
    got = _rust(_line(bare, LIST), bare, real_rs)
    assert (got.returncode, got.stdout) == (ds_route.NOT_ROUTED, b"")
    (bare / "state" / "studio.db").write_bytes(b"not a database, but not empty either")
    got = _rust(_line(bare, LIST), bare, real_rs)
    assert (got.returncode, got.stdout) == (ds_route.NOT_ROUTED, b"")


def test_no_home_at_all_is_left_to_python(homes, real_rs):
    _, rs = homes
    got = _rust(LIST, rs, real_rs)
    assert (got.returncode, got.stdout) == (ds_route.NOT_ROUTED, b"")


def test_the_environment_names_the_home_when_the_flag_does_not(homes, real_rs):
    py, rs = homes
    expected = _ds(LIST, py, DS_FORCE_PYTHON="1", DREAM_STUDIO_HOME=str(py))
    got = _rust(LIST, rs, real_rs, DREAM_STUDIO_HOME=str(rs))
    assert (got.returncode, got.stdout) == (expected.returncode, expected.stdout)
    assert got.returncode == 0


# --- the reads that open the authority without migrating it ----------------------------------

#: `client` and `profile` reads use a bare `sqlite3.connect`: no migration, no refusal.
UNMIGRATED = [
    ["client", "list"],
    ["client", "show", "zoe-co"],
    ["profile", "list"],
    ["profile", "show"],
]


@pytest.mark.parametrize("words", UNMIGRATED, ids=" ".join)
def test_a_client_read_answers_from_a_database_python_would_have_migrated(
    homes, tmp_path, real_rs, words
):
    released = int(RELEASED.read_text(encoding="utf-8").strip())
    py, rs = _copy_home(homes, tmp_path, "behind-" + "-".join(words))
    for home in (py, rs):
        _edit(home, f"DELETE FROM _schema_version WHERE version >= {released};")
    expected = _ds(_line(py, words), py, DS_FORCE_PYTHON="1")
    got = _rust(_line(rs, words), rs, real_rs)
    assert expected.returncode == 0 and expected.stdout
    assert (got.returncode, got.stdout) == (expected.returncode, expected.stdout)


def test_no_active_profile_is_what_python_prints(homes, tmp_path, real_rs):
    py, rs = _copy_home(homes, tmp_path, "no-profile")
    for home in (py, rs):
        _edit(home, "DELETE FROM business_profiles;")
    for words in (["profile", "show"], ["profile", "list"]):
        expected = _ds(_line(py, words), py, DS_FORCE_PYTHON="1")
        got = _rust(_line(rs, words), rs, real_rs)
        assert (got.returncode, got.stdout) == (expected.returncode, expected.stdout), words
    assert b"No active profile." in got.stdout or b'"profiles": []' in got.stdout


def test_a_read_of_a_table_the_database_lacks_is_left_to_python(homes, tmp_path, real_rs):
    _, rs = _copy_home(homes, tmp_path, "no-profile-table")
    _edit(rs, "DROP TABLE business_profiles;")
    got = _rust(_line(rs, ["profile", "show"]), rs, real_rs)
    assert (got.returncode, got.stdout) == (ds_route.NOT_ROUTED, b"")


# --- the comparison can fail ----------------------------------------------------------------


def test_a_changed_rust_answer_is_caught(homes, tmp_path, real_rs):
    """Mutation check: a binary that prints one extra line must fail the comparison."""
    mutant, _log = recording_wrapper(tmp_path, real_rs, mutate=True)
    with pytest.raises(AssertionError):
        test_a_query_answers_as_python_does(homes, mutant, ["work-order", "list"])


def test_a_query_added_to_the_list_without_a_rust_side_is_caught(homes, monkeypatch, real_rs):
    monkeypatch.setitem(
        ds_route.QUERY_SHAPES, ("work-order", "board-state"), (1, ("--project",), ())
    )
    py, rs = homes
    got = _rust(_line(rs, ["work-order", "board-state", WO(1), "--project", P1]), rs, real_rs)
    assert got.returncode == ds_route.NOT_ROUTED
    with pytest.raises(AssertionError):
        test_a_query_answers_as_python_does(
            homes, real_rs, ["work-order", "board-state", WO(1), "--project", P1]
        )


def test_the_binary_is_found():
    assert _real_binary().is_file()
