"""Every command the `ds` launcher hands to Rust, run through both implementations.

Machine-specific: it needs the `ds-rs` binary (`DS_RS_BIN`). Marked install_check, so it is never
collected by default and FAILS (never skips) when the binary is absent. The Rust CI job runs it
against the release build.

    DS_RS_BIN=rust/target/debug/ds-rs py -m pytest -m install_check tests/install_checks/test_ds_rust_routing.py

For each entry of `ds_route.ROUTED` the same invocation runs against two identical, isolated
homes: once with Python forced (`DS_FORCE_PYTHON=1`), once through `ds-rs ds`. Standard output
(byte for byte, line endings included) and the exit code must be equal, and so must what the
command left in the authority and the spool. A command on the list that Rust answers differently
fails here; `test_a_changed_rust_answer_is_caught` proves the comparison can fail.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from interfaces.cli import ds_route

pytestmark = pytest.mark.install_check

REPO_ROOT = Path(__file__).resolve().parents[2]
DS_PY = REPO_ROOT / "interfaces" / "cli" / "ds.py"


#: The routed commands that take no operand and no option: the ones this file runs. The shaped
#: commands (`ds_route.COMMAND_SHAPES`) take operands and are run by test_ds_rust_wo_routing.py.
WORDS_ONLY = ds_route.ROUTED - set(ds_route.COMMAND_SHAPES)


def _real_binary() -> Path:
    named = os.environ.get("DS_RS_BIN")
    assert named and Path(named).is_file(), "ds-rs is not built: set DS_RS_BIN to the binary"
    return Path(named)


@pytest.fixture
def real_rs() -> Path:
    return _real_binary()


def _env(home: Path, **extra: str) -> dict[str, str]:
    """A clean environment: no inherited Dream Studio location, `home` as the only home."""
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("DS_", "DREAM_STUDIO_", "CLAUDE_"))
    }
    env["HOME"] = env["USERPROFILE"] = str(home / "userprofile")
    env.update(extra)
    return env


def _ds(args: list[str], home: Path, **extra: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(DS_PY), *args],
        env=_env(home, **extra),
        capture_output=True,
        timeout=300,
        check=False,
    )


def _event(n: int) -> dict:
    return {
        "event_id": f"00000000-0000-4000-8000-{n:012d}",
        "event_type": "client.created",
        "schema_version": 1,
        "timestamp": f"2026-03-01T10:00:{n:02d}Z",
        "payload": {"client_id": f"c-{n}", "name": f"Client {n}"},
    }


#: Name -> what is put in the inbox. A string is written as is; a dict as JSON.
INBOXES = {
    "empty inbox": {},
    "three events": {f"e{n}.json": _event(n) for n in (1, 2, 3)},
    "events and failures": {
        "e1.json": _event(1),
        "missing-fields.json": {"event_type": "client.created"},
        "garbage.json": "this is not json",
        "e2.json": _event(2),
    },
}


def make_home(root: Path, name: str, inbox: dict) -> Path:
    """An authority migrated by Python, and a spool holding `inbox`."""
    home = root / name
    (home / "userprofile").mkdir(parents=True)
    created = _ds(["--home", str(home), "migrate", "init"], home, DS_FORCE_PYTHON="1")
    assert created.returncode == 0, created.stderr.decode()
    spool = home / "events" / "spool"
    spool.mkdir(parents=True, exist_ok=True)
    for filename, content in inbox.items():
        text = content if isinstance(content, str) else json.dumps(content)
        (spool / filename).write_text(text, encoding="utf-8")
    return home


def left_behind(home: Path) -> dict:
    """What a command leaves: file names per spool state, and the canonical events written."""
    spool = home / "events"
    names = {
        state: sorted(p.name for p in (spool / state).glob("*.json"))
        for state in ("spool", "processing", "processed", "failed")
    }
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        events = {
            table: sorted(r[0] for r in conn.execute(f"SELECT event_id FROM {table}"))
            for table in ("business_canonical_events", "ai_canonical_events")
        }
    return {"files": names, "events": events}


#: The spool commands this file checks against an inbox. The read-only queries and the work-order
#: commands and the local reads have their own files (`test_ds_rust_query_routing.py`,
#: `test_ds_rust_wo_routing.py`, `test_ds_rust_routing_local_reads.py`: they need a seeded authority or a
#: home state, not an inbox) and the projection commands their own section below.
SPOOL_ROUTES = [("spool", "ingest")]


def command_line(home: Path, words: tuple[str, ...]) -> list[str]:
    return ["--home", str(home), *words]


def compare(tmp_path: Path, words: tuple[str, ...], inbox: dict, rs_bin: Path) -> None:
    """Run `words` in Python and in Rust on identical homes; fail on any difference."""
    python_home = make_home(tmp_path, "py", inbox)
    rust_home = make_home(tmp_path, "rs", inbox)

    expected = _ds(command_line(python_home, words), python_home, DS_FORCE_PYTHON="1")
    # Through `ds-rs ds` itself, so a refusal (exit 78, which the launcher would turn into
    # Python) cannot pass for agreement.
    got = subprocess.run(
        [str(rs_bin), "ds", *command_line(rust_home, words)],
        env=_env(rust_home),
        capture_output=True,
        timeout=300,
        check=False,
    )
    assert got.returncode != ds_route.NOT_ROUTED, got.stderr.decode()
    assert got.stdout == expected.stdout, (got.stdout, expected.stdout)
    assert got.returncode == expected.returncode
    assert left_behind(rust_home) == left_behind(python_home)


def test_the_two_routed_lists_agree(real_rs):
    listed = subprocess.run(
        [str(real_rs), "ds", "--routes"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout
    assert {tuple(r) for r in json.loads(listed)} == set(ds_route.ROUTED)


@pytest.mark.parametrize("words", SPOOL_ROUTES, ids=" ".join)
@pytest.mark.parametrize("inbox_name", INBOXES)
def test_a_routed_command_answers_as_python_does(tmp_path, real_rs, words, inbox_name):
    compare(tmp_path, words, INBOXES[inbox_name], real_rs)


@pytest.mark.parametrize("words", SPOOL_ROUTES, ids=" ".join)
def test_a_routed_command_through_the_launcher_runs_rust_and_prints_what_python_prints(
    tmp_path, real_rs, words
):
    """`ds.py` itself: the Rust binary is called (a recording wrapper proves it) and the
    answer equals the forced-Python answer."""
    inbox = INBOXES["three events"]
    python_home = make_home(tmp_path, "py", inbox)
    rust_home = make_home(tmp_path, "rs", inbox)
    wrapper, log = recording_wrapper(tmp_path, real_rs)

    expected = _ds(command_line(python_home, words), python_home, DS_FORCE_PYTHON="1")
    routed = _ds(command_line(rust_home, words), rust_home, DS_RS_BIN=str(wrapper))
    assert len(log.read_text().splitlines()) == 1, "the launcher did not call the Rust binary"
    assert (routed.stdout, routed.returncode) == (expected.stdout, expected.returncode)
    assert left_behind(rust_home) == left_behind(python_home)


def test_ds_force_python_does_not_call_the_binary(tmp_path, real_rs):
    home = make_home(tmp_path, "h", INBOXES["empty inbox"])
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    done = _ds(
        command_line(home, ("spool", "ingest")),
        home,
        DS_RS_BIN=str(wrapper),
        DS_FORCE_PYTHON="1",
    )
    assert done.returncode == 0 and not log.exists()


def test_a_home_with_no_authority_is_left_to_python(tmp_path, real_rs):
    """Rust declines (exit 78) where Python's creation guard decides; Python then answers."""
    home = tmp_path / "bare"
    (home / "userprofile").mkdir(parents=True)
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    direct = subprocess.run(
        [str(real_rs), "ds", *command_line(home, ("spool", "ingest"))],
        env=_env(home),
        capture_output=True,
        check=False,
    )
    assert direct.returncode == ds_route.NOT_ROUTED and direct.stdout == b""
    routed = _ds(command_line(home, ("spool", "ingest")), home, DS_RS_BIN=str(wrapper))
    forced = _ds(command_line(home, ("spool", "ingest")), home, DS_FORCE_PYTHON="1")
    assert log.exists(), "Rust was asked first"
    assert (routed.stdout, routed.returncode) == (forced.stdout, forced.returncode)


def recording_wrapper(tmp_path: Path, real: Path, *, mutate: bool = False) -> tuple[Path, Path]:
    """A `ds-rs` that logs each call, runs the real binary, and (mutate) changes its output."""
    log = tmp_path / "rust-calls.log"
    if os.name == "nt":
        wrapper = tmp_path / f"wrap{'-mut' if mutate else ''}.cmd"
        wrapper.write_text(
            "@echo off\r\n"
            f'echo %*>> "{log}"\r\n'
            f'"{real}" %*\r\n'
            "set rc=%ERRORLEVEL%\r\n"
            + ("if %rc%==0 echo mutated\r\n" if mutate else "")
            + "exit /b %rc%\r\n"
        )
    else:
        wrapper = tmp_path / f"wrap{'-mut' if mutate else ''}"
        wrapper.write_text(
            "#!/bin/sh\n"
            f'echo "$@" >> "{log}"\n'
            f'"{real}" "$@"\nrc=$?\n'
            + ("[ $rc -eq 0 ] && echo mutated\n" if mutate else "")
            + "exit $rc\n"
        )
        wrapper.chmod(0o755)
    return wrapper, log


def test_a_changed_rust_answer_is_caught(tmp_path, real_rs):
    """Mutation check: a binary that prints one extra line must fail the comparison."""
    mutant, _log = recording_wrapper(tmp_path, real_rs, mutate=True)
    with pytest.raises(AssertionError):
        compare(tmp_path, ("spool", "ingest"), INBOXES["three events"], mutant)


def test_a_command_added_to_the_list_without_a_rust_side_is_caught(tmp_path, real_rs, monkeypatch):
    """Mutation check: list a command Rust does not answer. `ds-rs ds` declines it, and both the
    route-list comparison and the per-command comparison fail."""
    unanswered = ("projection", "dead-letter", "list")
    monkeypatch.setattr(ds_route, "ROUTED", frozenset({*ds_route.ROUTED, unanswered}))
    listed = json.loads(
        subprocess.run(
            [str(real_rs), "ds", "--routes"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        ).stdout
    )
    assert {tuple(r) for r in listed} != set(ds_route.ROUTED)
    with pytest.raises(AssertionError):
        compare(tmp_path, unanswered, {}, real_rs)


# ---- ds projection list / ds projection status NAME -------------------------------------------
#
# Python builds the projection engine as soon as it has a row to show (WAL mode, the pending
# migrations, the six registrations), so Rust answers only the two paths on which Python never
# reaches the engine and declines (exit 78) everything else. Each case below is run through both
# implementations on identical homes; an answered case must match on stdout, stderr and exit
# code and leave the authority byte for byte as it was, a declined one must print nothing.

PROJECTION_ROWS = ("work_order_projection", "task_projection")


def projection_home(root: Path, name: str, rows: tuple[str, ...] = ()) -> Path:
    home = make_home(root, name, {})
    if rows:
        # Closed, not just committed: the last connection to close checkpoints a WAL database,
        # and the byte comparisons below need that done before they take their baseline.
        conn = sqlite3.connect(home / "state" / "studio.db")
        try:
            with conn:
                conn.executemany(
                    "INSERT INTO projection_state (projection_name) VALUES (?)",
                    [(r,) for r in rows],
                )
        finally:
            conn.close()
    return home


def authority_bytes(home: Path) -> bytes:
    """The authority database file itself."""
    return (home / "state" / "studio.db").read_bytes()


def sidecars(home: Path) -> list[str]:
    """The files beside it (`-wal`, `-shm`): opening a WAL database read-only creates them."""
    return sorted(p.name for p in (home / "state").glob("studio.db*"))


def run_rust(binary: Path, home: Path, words: tuple[str, ...], **extra: str):
    return subprocess.run(
        [str(binary), "ds", *command_line(home, words)],
        env=_env(home, **extra),
        capture_output=True,
        timeout=300,
        check=False,
    )


#: (id, rows in projection_state, words) for the paths Rust answers.
ANSWERED = [
    ("list, nothing registered", (), ("projection", "list")),
    ("status, nothing registered", (), ("projection", "status", "work_order_projection")),
    ("status, an unknown name", PROJECTION_ROWS, ("projection", "status", "no_such_projection")),
    ("status, a name with SQL in it", PROJECTION_ROWS, ("projection", "status", "x' OR '1'='1")),
    ("status, an empty name", PROJECTION_ROWS, ("projection", "status", "")),
]

#: (id, rows, words): Rust declines and Python answers.
DECLINED = [
    ("list with rows", PROJECTION_ROWS, ("projection", "list")),
    ("status of a known projection", PROJECTION_ROWS, ("projection", "status", PROJECTION_ROWS[0])),
    ("status, a name Python may not print", (), ("projection", "status", "caf\u00e9")),
    (
        "rebuild (prints a wall-clock duration, builds the engine)",
        (),
        ("projection", "rebuild", "x"),
    ),
    ("dead-letter list", (), ("projection", "dead-letter", "list")),
    ("analyze aggregate (prints a wall-clock timestamp)", (), ("analyze", "aggregate")),
    ("status with an extra word", (), ("projection", "status", "a", "b")),
]


@pytest.mark.parametrize(("rows", "words"), [c[1:] for c in ANSWERED], ids=[c[0] for c in ANSWERED])
def test_a_projection_command_answers_as_python_does(tmp_path, real_rs, rows, words):
    python_home = projection_home(tmp_path, "py", rows)
    rust_home = projection_home(tmp_path, "rs", rows)
    before, python_before = authority_bytes(rust_home), authority_bytes(python_home)
    expected = _ds(command_line(python_home, words), python_home, DS_FORCE_PYTHON="1")
    got = run_rust(real_rs, rust_home, words)
    assert got.returncode != ds_route.NOT_ROUTED, got.stderr.decode()
    assert got.stdout == expected.stdout, (got.stdout, expected.stdout)
    assert got.stderr == expected.stderr, (got.stderr, expected.stderr)
    assert got.returncode == expected.returncode
    # Neither side wrote anything: the authority is the bytes it was.
    assert authority_bytes(rust_home) == before
    assert authority_bytes(python_home) == python_before
    assert sidecars(rust_home) == sidecars(python_home)


def test_the_projection_list_names_the_database_from_the_environment_too(tmp_path, real_rs):
    """No `--home`: `DREAM_STUDIO_DB_PATH` alone says where the authority is."""
    words = ("projection", "list")
    homes = [projection_home(tmp_path, side) for side in ("py", "rs")]
    results = []
    for home, force in zip(homes, ("1", None)):
        extra = {"DREAM_STUDIO_DB_PATH": str(home / "state" / "studio.db")}
        if force:
            extra["DS_FORCE_PYTHON"] = force
            done = subprocess.run(
                [sys.executable, str(DS_PY), *words],
                env=_env(home, **extra),
                capture_output=True,
                timeout=300,
                check=False,
            )
        else:
            done = subprocess.run(
                [str(real_rs), "ds", *words],
                env=_env(home, **extra),
                capture_output=True,
                timeout=300,
                check=False,
            )
        results.append((done.stdout, done.stderr, done.returncode))
    assert results[1][2] != ds_route.NOT_ROUTED, results[1]
    assert results[0] == results[1]
    assert results[0][0].strip() == b"No projections registered."


@pytest.mark.parametrize(("rows", "words"), [c[1:] for c in DECLINED], ids=[c[0] for c in DECLINED])
def test_a_projection_command_rust_cannot_answer_identically_is_declined(
    tmp_path, real_rs, rows, words
):
    home = projection_home(tmp_path, "h", rows)
    before = authority_bytes(home)
    got = run_rust(real_rs, home, words)
    assert got.returncode == ds_route.NOT_ROUTED, (got.returncode, got.stdout, got.stderr)
    assert got.stdout == b"" and got.stderr == b""
    assert authority_bytes(home) == before, "a declining Rust must not touch the authority"


@pytest.mark.parametrize("state", ["no file", "empty file", "no table"])
def test_a_projection_command_with_no_usable_authority_is_declined(tmp_path, real_rs, state):
    home = tmp_path / "bare"
    (home / "userprofile").mkdir(parents=True)
    if state != "no file":
        (home / "state").mkdir()
        db = home / "state" / "studio.db"
        db.write_bytes(b"")
        if state == "no table":
            conn = sqlite3.connect(db)
            try:
                with conn:
                    conn.execute("CREATE TABLE other (a)")
            finally:
                conn.close()
    for words in (("projection", "list"), ("projection", "status", "x")):
        got = run_rust(real_rs, home, words)
        assert got.returncode == ds_route.NOT_ROUTED and got.stdout == b""


@pytest.mark.parametrize(
    "words",
    [("projection", "list"), ("projection", "status", "no_such_projection")],
    ids=" ".join,
)
def test_a_routed_projection_command_through_the_launcher_runs_rust(tmp_path, real_rs, words):
    python_home = projection_home(tmp_path, "py", PROJECTION_ROWS if words[1] == "status" else ())
    rust_home = projection_home(tmp_path, "rs", PROJECTION_ROWS if words[1] == "status" else ())
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    expected = _ds(command_line(python_home, words), python_home, DS_FORCE_PYTHON="1")
    routed = _ds(command_line(rust_home, words), rust_home, DS_RS_BIN=str(wrapper))
    assert len(log.read_text().splitlines()) == 1, "the launcher did not call the Rust binary"
    assert (routed.stdout, routed.stderr, routed.returncode) == (
        expected.stdout,
        expected.stderr,
        expected.returncode,
    )


@pytest.mark.parametrize(("rows", "words"), [c[1:] for c in DECLINED[:2]], ids=["list", "status"])
def test_a_declined_projection_command_is_answered_by_python_through_the_launcher(
    tmp_path, real_rs, rows, words
):
    python_home = projection_home(tmp_path, "py", rows)
    rust_home = projection_home(tmp_path, "rs", rows)
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    expected = _ds(command_line(python_home, words), python_home, DS_FORCE_PYTHON="1")
    routed = _ds(command_line(rust_home, words), rust_home, DS_RS_BIN=str(wrapper))
    assert log.exists(), "Rust was asked first"
    assert (routed.stdout, routed.returncode) == (expected.stdout, expected.returncode)
    assert routed.returncode == 0 and routed.stdout, "Python answered"


@pytest.mark.parametrize("words", [("projection", "rebuild", "x"), ("analyze", "aggregate")])
def test_the_commands_that_cannot_be_byte_equal_stay_on_python(tmp_path, real_rs, words):
    """`projection rebuild` prints a wall-clock duration and `analyze aggregate` a timestamp."""
    assert words not in ds_route.ROUTED and not ds_route.is_routed(words)
    said = subprocess.run(
        [sys.executable, str(DS_PY), "--which-impl", *words],
        env=_env(tmp_path, DS_RS_BIN=str(real_rs)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    assert json.loads(said.stdout)["implementation"] == "python"


def test_a_changed_projection_answer_is_caught(tmp_path, real_rs):
    """Mutation check: a binary that prints one extra line must fail the projection comparison."""
    mutant, _log = recording_wrapper(tmp_path, real_rs, mutate=True)
    words = ("projection", "list")
    python_home = projection_home(tmp_path, "py")
    rust_home = projection_home(tmp_path, "rs")
    expected = _ds(command_line(python_home, words), python_home, DS_FORCE_PYTHON="1")
    got = run_rust(mutant, rust_home, words)
    assert got.stdout != expected.stdout
