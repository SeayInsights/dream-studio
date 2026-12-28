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


#: The spool commands this file checks against an inbox; the read-only queries, the work-order
#: commands and the local reads have their own files (`test_ds_rust_query_routing.py`,
#: `test_ds_rust_wo_routing.py`, `test_ds_rust_routing_local_reads.py`) because they need a
#: seeded authority or a home state, not an inbox.
SPOOL_COMMANDS = sorted(
    ds_route.ROUTED
    - set(ds_route.QUERY_SHAPES)
    - set(ds_route.COMMAND_SHAPES)
    - ds_route.LOCAL_READS
)


@pytest.mark.parametrize("words", SPOOL_COMMANDS, ids=" ".join)
@pytest.mark.parametrize("inbox_name", INBOXES)
def test_a_routed_command_answers_as_python_does(tmp_path, real_rs, words, inbox_name):
    compare(tmp_path, words, INBOXES[inbox_name], real_rs)


@pytest.mark.parametrize("words", SPOOL_COMMANDS, ids=" ".join)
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
    monkeypatch.setattr(ds_route, "ROUTED", frozenset({*ds_route.ROUTED, ("projection", "list")}))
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
        compare(tmp_path, ("projection", "list"), {}, real_rs)
