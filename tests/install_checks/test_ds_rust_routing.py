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

import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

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
    with contextlib.closing(sqlite3.connect(home / "state" / "studio.db")) as conn:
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


#: The spool commands this file checks against an inbox. The read-only queries, the work-order
#: commands and the local reads have their own files (`test_ds_rust_query_routing.py`,
#: `test_ds_rust_wo_routing.py`, `test_ds_rust_routing_local_reads.py`: they need a seeded authority
#: or a home state, not an inbox); the authority doors and the projection commands are the sections
#: below.
SPOOL_ROUTES = [("spool", "ingest")]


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


# ---------------------------------------------------------------------------------------------
# The authority doors: ds client | profile | project | milestone | design-brief | task
#
# These write ids and timestamps, so two runs never print the same bytes. The comparison is
# therefore made on text with the VOLATILE FIELDS REPLACED, and nothing else (`normalize`):
#
#   * a UUID (8-4-4-4-12 hex)                                    -> <uuid>
#   * an ISO-8601 instant (`2026-12-28T16:19:45.123456+00:00`,
#     `...Z`, or with a space for the `T`)                        -> <timestamp>
#
# Paths are NOT normalized: each implementation runs the whole scenario in the same directory
# (`<tmp>/run`, wiped between the two runs), so every path it prints or stores is identical.
# What the normalizer cannot see is that two <uuid>s are the same id, or that a <timestamp> is
# the right one; the pinned-id, pinned-clock golden tests in rust/ds-doors/tests/authority_parity.rs
# check both. `test_the_normalizer_*` below pin what it does and does not erase.
# ---------------------------------------------------------------------------------------------

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:\+00:00|Z)?")


def normalize(text: str) -> str:
    """Replace the two kinds of volatile field a door writes: UUIDs and timestamps.

    A door also prints the first eight characters of an id it just minted ("Milestone created:
    859e8af2"). That prefix is the same volatile field, so it is erased -- but only when the full
    UUID it abbreviates is in the same text; a bare eight-hex word is never touched.
    """
    for ident in set(_UUID.findall(text)):
        text = re.sub(rf"\b{ident[:8]}\b(?!-)", "<uuid>", text, flags=re.IGNORECASE)
    return _INSTANT.sub("<timestamp>", _UUID.sub("<uuid>", text))


def test_the_normalizer_erases_uuids_and_timestamps_and_nothing_else():
    ident = "0b6c1c7e-3f0a-4f0e-9d11-6f1c2b3a4d5e"
    assert normalize(ident) == "<uuid>"
    assert normalize(f"a {ident} b {ident.upper()}") == "a <uuid> b <uuid>"
    # The short form of an id is erased when its full form is in the same text, and only then.
    assert normalize(f"made {ident[:8]} ({ident})") == "made <uuid> (<uuid>)"
    assert normalize(f"made {ident[:8]}") == f"made {ident[:8]}"
    for instant in (
        "2026-12-28T16:19:45+00:00",
        "2026-12-28T16:19:45.123456+00:00",
        "2026-12-28T16:19:45Z",
        "2026-12-28 16:19:45",
    ):
        assert normalize(f'"created_at": "{instant}"') == '"created_at": "<timestamp>"'
    # Everything else stays: names, statuses, counts, a date with no time, a short hex id.
    kept = '{"name": "Acme", "status": "active", "count": 3, "day": "2026-12-28", "id": "0b6c1c7e"}'
    assert normalize(kept) == kept
    # A near miss is not a UUID.
    assert normalize("0b6c1c7e-3f0a-4f0e-9d11") == "0b6c1c7e-3f0a-4f0e-9d11"


def test_the_normalizer_can_still_tell_two_answers_apart():
    assert normalize('{"client_id": "acme", "status": "active"}') != normalize(
        '{"client_id": "acme", "status": "archived"}'
    )


#: What a scenario's tables hold after it ran: the tables the doors write, whole.
_DOOR_TABLES = {
    "business_clients": "client_id",
    "business_profiles": "profile_id",
    "business_projects": "project_id",
    "business_milestones": "milestone_id",
    "business_work_orders": "work_order_id",
    "business_tasks": "task_id",
    "business_design_briefs": "brief_id",
    "ds_config": "key",
    "business_canonical_events": "event_id",
}


def _snapshot(home: Path, work: Path) -> dict:
    """The tables, the spool and the marker files a scenario left, normalized and ordered so
    that a different id order cannot make two equal runs look different."""
    tables: dict[str, list[str]] = {}
    with contextlib.closing(sqlite3.connect(home / "state" / "studio.db")) as conn:
        for table, order in _DOOR_TABLES.items():
            cur = conn.execute(f"SELECT * FROM {table} ORDER BY {order}")
            names = [d[0] for d in cur.description]
            tables[table] = sorted(
                normalize(json.dumps(dict(zip(names, row)), sort_keys=True, default=str))
                for row in cur.fetchall()
            )
    spool = {}
    for state in ("spool", "processing", "processed", "failed"):
        spool[state] = sorted(
            normalize(
                json.dumps(
                    json.loads((home / "events" / state / name).read_text(encoding="utf-8")),
                    sort_keys=True,
                )
            )
            for name in sorted(p.name for p in (home / "events" / state).glob("*.json"))
        )
    markers = {
        str(p.relative_to(work)): normalize(p.read_bytes().decode("utf-8"))
        for p in sorted(work.rglob(".dream-studio-project"))
    }
    return {"tables": tables, "spool": spool, "markers": markers}


def _run_python(args: list[str], home: Path, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(DS_PY), *args],
        env=_env(home, DS_FORCE_PYTHON="1"),
        cwd=cwd,
        capture_output=True,
        timeout=300,
        check=False,
    )


def _run_rust(rs_bin: Path, args: list[str], home: Path, cwd: Path, **extra: str):
    return subprocess.run(
        [str(rs_bin), "ds", *args],
        env=_env(home, **extra),
        cwd=cwd,
        capture_output=True,
        timeout=300,
        check=False,
    )


def _text(raw: bytes) -> str:
    return normalize(raw.decode("utf-8", errors="replace"))


#: A scenario step is one of:
#:   ["client", "create", ...]            a `ds` line, answered by Rust
#:   ("declined", [...])                  a `ds` line Rust must decline (exit 78, nothing written);
#:                                        through the launcher Python then answers it
#:   ("sql", statement)                   seed a row no ported command creates
#:   ("write", relative path, text)       a file under the work directory
#:   ("git", relative dir, *args)         git in a work directory
#: `{WORK}` is the work directory; `{project_id}`, `{milestone_id}`, `{brief_id}`, `{profile_id}`
#: are the ids the last command printed under that key.
_LONG = "What this milestone is for and what it delivers, in enough words to pass the floor."

DOOR_SCENARIOS: dict[str, list] = {
    "client lifecycle": [
        ["client", "create", "--name", "Acme Corp", "--description", "The first client"],
        ["client", "create", "--name", "Zurich & Sons"],
        ["client", "list"],
        ["client", "show", "acme-corp"],
        ["client", "show", "nobody"],
        ["client", "archive", "acme-corp"],
        ["client", "list"],
        ["client", "list", "--include-archived"],
        ["client", "delete", "zurich-sons"],
        ["client", "list", "--include-archived"],
        ("declined", ["client", "cost"]),
        ("declined", ["client", "create", "--na", "Abbreviated"]),
    ],
    "client attach and detach": [
        ("write", "alpha/README.md", "a project\n"),
        ["client", "create", "--name", "Acme"],
        ["project", "register", "--name", "Alpha", "--path", "{WORK}/alpha"],
        ["client", "attach", "{project_id}", "--client", "acme"],
        ["client", "attach", "{project_id}", "--client", "nobody"],
        ["client", "attach", "no-such-project", "--client", "acme"],
        ["client", "show", "acme"],
        ["client", "detach", "{project_id}"],
        ["client", "show", "acme"],
        ["client", "delete", "acme"],
    ],
    "profile lifecycle": [
        ["profile", "show"],
        ["profile", "create", "--name", "Main", "--client", "nobody"],
        ["client", "create", "--name", "Acme"],
        ["profile", "create", "--name", "Main", "--client", "acme"],
        [
            "profile",
            "create",
            "--name",
            "Second",
            "--client",
            "seayinsights",
            "--mcp-client-name",
            "m",
        ],
        ["profile", "list"],
        ["profile", "switch", "{profile_id}"],
        ["profile", "switch", "no-such-profile"],
        ["profile", "show"],
    ],
    "project lifecycle": [
        ("write", "alpha/README.md", "a project\n"),
        ("git", "alpha", "init", "-q"),
        ("git", "alpha", "remote", "add", "origin", "https://example.com/alpha.git"),
        ("write", "plain/notes.txt", "no git\n"),
        ("write", "taken/.dream-studio-project", '{"project_id": "someone-else"}'),
        ["client", "create", "--name", "Acme"],
        ["project", "register", "--name", "Alpha", "--path", "{WORK}/alpha"],
        ["project", "register", "--name", "Alpha Again", "--path", "{WORK}/alpha"],
        ["project", "onboard", "{WORK}/plain", "--description", "A plain directory", "--plan"],
        [
            "project",
            "onboard",
            "{WORK}/plain",
            "--description",
            "A plain directory",
            "--client",
            "acme",
        ],
        ["project", "onboard", "{WORK}/plain/notes.txt", "--description", "A file"],
        ["project", "list"],
        # The query shape of `project list` (ds-queries) carries neither flag: Python answers.
        ("declined", ["project", "list", "--client", "acme"]),
        ("declined", ["project", "list", "--by-client"]),
        ["project", "status", "{project_id}"],
        ["project", "deactivate", "{project_id}"],
        ["project", "list", "--status", "paused"],
        ["project", "set-active", "{project_id}"],
        ["project", "set-active", "nope"],
        ["project", "delete", "{project_id}"],
        ["project", "delete", "{project_id}"],
        ("declined", ["project", "register", "--name", "Taken", "--path", "{WORK}/taken"]),
        ("declined", ["project", "register", "--name", "Missing", "--path", "{WORK}/missing"]),
        ("declined", ["project", "start", "{project_id}"]),
    ],
    "milestone lifecycle": [
        (
            "sql",
            "INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at) VALUES ('p1', 'P', 'd', 'active', '2029-12-01T00:00:00+00:00', '2029-12-01T00:00:00+00:00')",
        ),
        ["milestone", "create", "p1", "--title", "Short", "--description", "short"],
        ["milestone", "create", "nope", "--title", "T", "--description", _LONG],
        ["milestone", "create", "p1", "--title", "First", "--description", _LONG, "--order", "2"],
        ["milestone", "list", "p1"],
        ["milestone", "close", "{milestone_id}", "--message", "Shipped it."],
        ["milestone", "close", "{milestone_id}", "--message", "again"],
        ["milestone", "close", "{milestone_id}", "--message", "x", "--force"],
        ["milestone", "delete", "{milestone_id}", "--reason", "Wrong plan"],
        ["milestone", "delete", "nope", "--reason", "gone"],
        ("declined", ["milestone", "close", "{milestone_id}"]),
        ("declined", ["milestone", "status", "{milestone_id}"]),
    ],
    "design brief lifecycle": [
        (
            "sql",
            "INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at) VALUES ('p1', 'P', 'd', 'active', '2029-12-01T00:00:00+00:00', '2029-12-01T00:00:00+00:00')",
        ),
        ["design-brief", "show", "p1"],
        ["design-brief", "create", "nope"],
        ["design-brief", "create", "p1"],
        ["design-brief", "create", "p1"],
        ["design-brief", "update", "{brief_id}", "--field", "purpose", "--value", "Sell things"],
        ["design-brief", "update", "{brief_id}", "--field", "bogus", "--value", "x"],
        ["design-brief", "set-system", "{brief_id}", "neon-chaos"],
        ["design-brief", "set-system", "{brief_id}", "tech-minimal"],
        ["design-brief", "lock", "{brief_id}"],
        ["design-brief", "lock", "{brief_id}"],
        ["design-brief", "update", "{brief_id}", "--field", "tone", "--value", "late"],
        ["design-brief", "show", "p1"],
        ("declined", ["design-brief", "reviewed-no-change", "p1", "--note", "still holds"]),
    ],
    "task pointer": [
        (
            "sql",
            "INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at) VALUES ('p1', 'P', 'd', 'active', '2029-12-01T00:00:00+00:00', '2029-12-01T00:00:00+00:00')",
        ),
        (
            "sql",
            "INSERT INTO business_milestones (milestone_id, project_id, title, description, status, created_at, updated_at, order_index) VALUES ('m1', 'p1', 'M', 'd', 'pending', '2029-12-01T00:00:00+00:00', '2029-12-01T00:00:00+00:00', 1)",
        ),
        (
            "sql",
            "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, status, created_at, description, work_order_type, updated_at, last_updated_at) VALUES ('w1', 'p1', 'm1', 'W', 'created', '2029-12-02T00:00:00+00:00', 'd', 'feature', '2029-12-02T00:00:00+00:00', '2029-12-02 00:00:00')",
        ),
        (
            "sql",
            "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, status, created_at, updated_at) VALUES ('t1', 'w1', 'p1', 'T', 'd', 'created', '2029-12-03T00:00:00+00:00', '2029-12-03T00:00:00+00:00')",
        ),
        ["task", "active"],
        ["task", "set-active", "nope"],
        ["task", "set-active", "t1"],
        ["task", "active"],
        ["task", "clear-active"],
        ["task", "clear-active"],
        # `task list` is a read, answered by ds-queries and checked in its own file.
        ("declined", ["task", "set-active", "t1", "--bogus"]),
    ],
}

_ID_KEYS = ("project_id", "milestone_id", "brief_id", "profile_id")
_ID_AT = {
    "project_id": re.compile(r'"project_id": "([^"]+)"'),
    "milestone_id": re.compile(r'"milestone_id": "([^"]+)"'),
    "brief_id": re.compile(r'"brief_id": "([^"]+)"|created: ([0-9a-f-]{36})'),
    "profile_id": re.compile(r'"profile_id": "([^"]+)"'),
}


def _remember(ids: dict[str, str], line: list[str], stdout: str) -> None:
    """Keep the ids a creating command printed (a read prints other ids under the same keys)."""
    if line[1] not in ("create", "register", "onboard"):
        return
    for key, pattern in _ID_AT.items():
        found = pattern.search(stdout)
        if found:
            ids[key] = next(g for g in found.groups() if g)


def _fill(word: str, work: Path, ids: dict[str, str]) -> str:
    word = word.replace("{WORK}", str(work))
    for key in _ID_KEYS:
        word = word.replace("{" + key + "}", ids.get(key, ""))
    return word


def _fresh(tmp_path: Path) -> tuple[Path, Path]:
    """A new migrated home and work directory at the SAME paths every time."""
    run = tmp_path / "run"
    if run.exists():
        shutil.rmtree(run)
    work = run / "work"
    work.mkdir(parents=True)
    home = make_home(run, "home", {})
    # `migrate init` stops at the released migration (the unreleased ones do not apply to a live
    # authority). The doors are ported against the head schema and decline any other, so move the
    # authority there the way an operator does: `ds migrate activate`.
    activated = _ds(
        ["--home", str(home), "migrate", "activate", "--confirm"], home, DS_FORCE_PYTHON="1"
    )
    assert activated.returncode == 0, activated.stderr.decode()
    return home, work


def _play(tmp_path: Path, steps: list, impl: str, rs_bin: Path, *, launcher: bool = False):
    """Run a scenario in one implementation; the transcript is what it printed and left."""
    home, work = _fresh(tmp_path)
    ids: dict[str, str] = {}
    transcript: list[dict] = []
    for step in steps:
        kind = step[0] if isinstance(step, tuple) else "ds"
        if kind == "sql":
            with contextlib.closing(sqlite3.connect(home / "state" / "studio.db")) as conn:
                conn.execute(step[1])
                conn.commit()
            continue
        if kind == "write":
            target = work / step[1]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(step[2], encoding="utf-8")
            continue
        if kind == "git":
            (work / step[1]).mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", *step[2:]], cwd=work / step[1], check=True, capture_output=True)
            continue
        line = step[1] if kind == "declined" else step
        words = [_fill(w, work, ids) for w in line]
        argv = ["--home", str(home), *words]
        if impl == "python":
            done = _run_python(argv, home, work)
        elif kind == "declined":
            # Rust declines before reading or writing anything...
            before = _snapshot(home, work)
            direct = _run_rust(rs_bin, argv, home, work)
            assert direct.returncode == ds_route.NOT_ROUTED, (words, direct.stderr.decode())
            assert direct.stdout == b"" and direct.stderr == b"", words
            assert _snapshot(home, work) == before, f"{words} wrote before declining"
            # ...and the launcher then runs Python, which answers.
            done = _ds(argv, home, DS_RS_BIN=str(rs_bin))
        else:
            done = _run_rust(rs_bin, argv, home, work)
            assert done.returncode != ds_route.NOT_ROUTED, (words, done.stderr.decode())
        stdout = done.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
        _remember(ids, words, stdout)
        transcript.append(
            {
                "line": [normalize(w) for w in words],
                "stdout": normalize(stdout),
                "code": done.returncode,
                "after": _snapshot(home, work),
            }
        )
    return transcript


@pytest.mark.parametrize("name", DOOR_SCENARIOS)
def test_an_authority_door_answers_and_leaves_what_python_does(tmp_path, real_rs, name):
    steps = DOOR_SCENARIOS[name]
    expected = _play(tmp_path, steps, "python", real_rs)
    got = _play(tmp_path, steps, "rust", real_rs)
    assert len(got) == len(expected)
    for number, (want, have) in enumerate(zip(expected, got)):
        assert have == want, f"{name}, command {number}: {want['line']}"


def test_every_door_command_is_exercised_by_a_scenario():
    """A command listed in ROUTED with no scenario would be routed on trust."""
    seen = set()
    for steps in DOOR_SCENARIOS.values():
        for step in steps:
            if isinstance(step, list):
                seen.add((step[0], step[1]))
    assert seen >= set(ds_route.DOOR_COMMANDS), sorted(set(ds_route.DOOR_COMMANDS) - seen)


def test_a_door_command_through_the_launcher_runs_rust(tmp_path, real_rs):
    """`ds.py` itself hands a door line to the Rust binary (a recording wrapper proves it) and
    the answer is the forced-Python answer."""
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    home, work = _fresh(tmp_path)
    line = ["--home", str(home), "client", "create", "--name", "Acme"]
    routed = _ds(line, home, DS_RS_BIN=str(wrapper))
    assert len(log.read_text().splitlines()) == 1, "the launcher did not call the Rust binary"
    snapshot = _snapshot(home, work)
    home, work = _fresh(tmp_path)
    forced = _ds(line, home, DS_FORCE_PYTHON="1")
    assert (normalize(routed.stdout.decode()), routed.returncode) == (
        normalize(forced.stdout.decode()),
        forced.returncode,
    )
    assert snapshot == _snapshot(home, work)


def test_which_impl_names_a_door_line_with_flags(tmp_path, real_rs):
    home, _work = _fresh(tmp_path)
    for line, impl in (
        (["--home", str(home), "client", "create", "--name", "Acme"], "rust"),
        (["--home", str(home), "client", "show", "acme"], "rust"),
        (["client", "create", "--name", "Acme"], "python"),
        (["--home", str(home), "client", "cost"], "python"),
        (["--home", str(home), "project", "start", "x"], "python"),
    ):
        done = _ds(["--which-impl", *line], home, DS_RS_BIN=str(real_rs))
        assert json.loads(done.stdout)["implementation"] == impl, line


def test_a_door_line_without_a_leading_home_or_an_authority_is_left_to_python(tmp_path, real_rs):
    home, work = _fresh(tmp_path)
    for line in (
        ["client", "list"],  # no --home: Python resolves the installed home
        ["client", "list", "--home", str(home)],  # --home after the command: argparse refuses it
        ["--home", str(tmp_path / "nowhere"), "client", "list"],
    ):
        direct = _run_rust(real_rs, line, home, work)
        assert direct.returncode == ds_route.NOT_ROUTED and direct.stdout == b"", line
    bare = tmp_path / "bare"
    (bare / "userprofile").mkdir(parents=True)
    direct = _run_rust(real_rs, ["--home", str(bare), "client", "list"], bare, bare)
    assert direct.returncode == ds_route.NOT_ROUTED and direct.stdout == b""


def test_a_changed_door_answer_is_caught(tmp_path, real_rs):
    """Mutation check: a binary that prints one extra line must fail the door comparison."""
    mutant, _log = recording_wrapper(tmp_path, real_rs, mutate=True)
    lines = DOOR_SCENARIOS["client lifecycle"]
    steps = [lines[0], lines[2]]
    expected = _play(tmp_path, steps, "python", real_rs)
    got = _play(tmp_path, steps, "rust", mutant)
    assert got != expected


def test_the_comparison_sees_what_a_command_left_behind(tmp_path, real_rs):
    """Mutation check: two runs that print the same text but leave different rows differ. Run
    the first command with and without the second: same first answer, different tables."""
    steps = DOOR_SCENARIOS["client lifecycle"][:2]
    both = _play(tmp_path, steps, "python", real_rs)
    one = _play(tmp_path, steps[:1], "python", real_rs)
    assert one[0]["stdout"] == both[0]["stdout"]
    assert one[0]["after"] == both[0]["after"]
    assert one[0]["after"] != both[1]["after"]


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


# ---------------------------------------------------------------------------
# Command prefixes (`ds_route.ROUTED_ARGS`): `ds-rs ds` parses their arguments itself.
#
# Every case runs the same line through Python (forced) and through `ds-rs ds` on two identical
# homes. An ANSWERED case must agree on stdout, stderr, the exit code and on what is left in the
# authority, the spool and the diagnostics directory. A DECLINED case must make `ds-rs ds` exit 78
# with nothing printed and nothing written, and Python must then answer by itself.
#
# THE NORMALIZER (the only tolerance, applied to both sides alike): the two homes sit at
# different paths and the commands stamp the clock, so `prefix_normalize` replaces the home path (also
# JSON-escaped) with <HOME>, ISO-8601 instants with <TS>, SQLite `datetime('now')` text with
# <TS>, `strftime('%Y%m%dT%H%M%SZ')` slugs with <SLUG>, and uuid4s with <UUID>. It rewrites nothing else: `test_the_normalizer_hides_only_what_it_names`
# proves a different status, count or name still differs.
# ---------------------------------------------------------------------------

_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:\+00:00|Z)")
_SQLITE_NOW = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
_SLUG = re.compile(r"\d{8}T\d{6}Z")
_ID8 = re.compile(r"[0-9a-f]{8}  ")
#: `ds diagnostics clear` lists the files in the directory's own order, which differs between
#: filesystems (both implementations enumerate it the same way on one machine, but a test must
#: not depend on that); only the order of this list is ignored.
_CLEARED = re.compile(r'("cleared": \[(\r?\n))((?:    "[^\r\n]*\r?\n)+)(  \])')
_UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def _sort_cleared(text: str) -> str:
    def ordered(m: re.Match) -> str:
        eol = m.group(2)
        items = sorted(line.removesuffix(",") for line in m.group(3).splitlines())
        return m.group(1) + ("," + eol).join(items) + eol + m.group(4)

    return _CLEARED.sub(ordered, text)


def _mask_listed_ids(text: str) -> str:
    """The first eight characters of a uuid4 in the ID column of `ds files list`: only the rows of
    that table (its header names the columns), never another table that starts with eight hex
    digits, such as a work order id."""
    out, in_table = [], False
    for line in text.splitlines(keepends=True):
        if line.startswith("ID        NAME ") and "CATEGORY" in line:
            in_table = True
        elif in_table and not line.startswith("-") and not _ID8.match(line):
            in_table = False
        out.append("<ID8>  " + line[10:] if in_table and _ID8.match(line) else line)
    return "".join(out)


def prefix_normalize(text: str, *homes: Path) -> str:
    for home in homes:
        shown = str(home.resolve())
        text = text.replace(shown, "<HOME>").replace(json.dumps(shown)[1:-1], "<HOME>")
    text = _sort_cleared(text)
    text = _ISO.sub("<TS>", text)
    text = _SQLITE_NOW.sub("<TS>", text)
    text = _SLUG.sub("<SLUG>", text)
    text = _mask_listed_ids(text)
    return _UUID4.sub("<UUID>", text)


def test_the_normalizer_hides_only_what_it_names(tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    a = f'{{"p": "{home}", "at": "2026-01-02T03:04:05.123456+00:00", "n": 1}}'
    b = f'{{"p": "{home}", "at": "2027-09-09T09:09:09+00:00", "n": 1}}'
    assert prefix_normalize(a, home) == prefix_normalize(b, home)
    assert prefix_normalize(a, home) != prefix_normalize(a.replace('"n": 1', '"n": 2'), home)
    assert prefix_normalize("resolved", home) != prefix_normalize("unresolved", home)
    assert prefix_normalize("2026-01-02 03:04:05", home) == "<TS>"
    assert prefix_normalize("backup-20260102T030405Z", home) == "backup-<SLUG>"
    assert prefix_normalize("backup-20260102T030405", home) == "backup-20260102T030405"
    # A uuid's first eight characters count only as a line's first column (`ds files list`).
    table = "ID        NAME  VER  CATEGORY\n-----\n59fa8c46  blank  1  planning\n"
    assert prefix_normalize(table, home) == (
        "ID        NAME  VER  CATEGORY\n-----\n<ID8>  blank  1  planning\n"
    )
    # The table ends at the first line that is not a row, and only that header opens one.
    two = "ID        NAME  VER  CATEGORY\n-----\n59fa8c46  a  1  p\ndone\naaaaaaaa  x\n"
    assert prefix_normalize(two, home) == (
        "ID        NAME  VER  CATEGORY\n-----\n<ID8>  a  1  p\ndone\naaaaaaaa  x\n"
    )
    other_header = "ID  OTHER\n-----\n59fa8c46  a\n"
    assert prefix_normalize(other_header, home) == other_header
    # Outside that table, eight hex digits at a line's start (a work order id) are not hidden.
    assert (
        prefix_normalize("59fa8c46  blank\nx 59fa8c46  y\n", home)
        == "59fa8c46  blank\nx 59fa8c46  y\n"
    )
    assert prefix_normalize("aaaaaaaa    outcome\n", home) == "aaaaaaaa    outcome\n"


def _cleared_doc(*names: str) -> str:
    body = ",\n".join(f'    "{n}"' for n in names)
    return '{\n  "ok": true,\n  "cleared": [\n' + body + "\n  ]\n}\n"


def test_the_cleared_list_is_compared_without_its_order_and_nothing_else(tmp_path):
    home = tmp_path
    a = _cleared_doc("empty.jsonl", "cwd-resolver.jsonl", "token-capture.jsonl")
    b = _cleared_doc("cwd-resolver.jsonl", "empty.jsonl", "token-capture.jsonl")
    assert a != b and prefix_normalize(a, home) == prefix_normalize(b, home)
    # Windows prints \r\n; the same order-insensitivity holds there, and the endings stay visible.
    crlf = lambda t: t.replace("\n", "\r\n")  # noqa: E731
    assert prefix_normalize(crlf(a), home) == prefix_normalize(crlf(b), home)
    assert prefix_normalize(crlf(a), home) != prefix_normalize(a, home)
    # A missing, an extra and a renamed entry, a different layout, or another list still differ.
    assert prefix_normalize(a, home) != prefix_normalize(
        _cleared_doc("empty.jsonl", "cwd-resolver.jsonl"), home
    )
    extra = _cleared_doc("empty.jsonl", "cwd-resolver.jsonl", "token-capture.jsonl", "x.jsonl")
    assert prefix_normalize(a, home) != prefix_normalize(extra, home)
    renamed = _cleared_doc("empty.jsonl", "cwd-resolver.jsonl", "token-capture2.jsonl")
    assert prefix_normalize(a, home) != prefix_normalize(renamed, home)
    assert prefix_normalize(a, home) != prefix_normalize(a.replace('    "', '      "'), home)
    other = '{\n  "items": [\n    "b",\n    "a"\n  ]\n}\n'
    assert prefix_normalize(other, home) != prefix_normalize(
        other.replace('"b",\n    "a"', '"a",\n    "b"'), home
    )


def _sql(home: Path, statements: list[tuple[str, tuple]]) -> None:
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        for sql, params in statements:
            conn.execute(sql, params)


def seed_config(home: Path) -> None:
    _sql(
        home,
        [
            ("INSERT INTO ds_config (key, value, updated_at) VALUES (?, ?, ?)", row)
            for row in (
                ("eval.friction_threshold", "3", "2026-01-01 00:00:00"),
                ("a.first", "caf\u00e9 \u2014 \U0001f600", "2026-01-02 00:00:00"),
                ("empty", "", "2026-01-03 00:00:00"),
            )
        ],
    )


def _escalation(wo, kind, status, reason, created="2026-03-01T10:00:00+00:00", **extra):
    return json.dumps(
        {
            "type": kind,
            "status": status,
            "reason": reason,
            "work_order_id": wo,
            "created_at": created,
            **extra,
        }
    )


def seed_escalations(home: Path) -> None:
    rows = [
        (
            "aaaaaaaa-1111-4111-8111-000000000001",
            "retrycap",
            _escalation(
                "aaaaaaaa-1111-4111-8111-000000000001",
                "retrycap",
                "unresolved",
                "retry cap reached",
            ),
            "2026-03-01T10:00:00+00:00",
        ),
        (
            "aaaaaaaa-1111-4111-8111-000000000001",
            "outcome",
            _escalation(
                "aaaaaaaa-1111-4111-8111-000000000001",
                "outcome",
                "unresolved",
                "x" * 60 + " caf\u00e9",
            ),
            "2026-03-02T10:00:00+00:00",
        ),
        (
            "bbbbbbbb-2222-4222-8222-000000000002",
            "retrycap",
            _escalation(
                "bbbbbbbb-2222-4222-8222-000000000002",
                "retrycap",
                "resolved",
                "was stuck",
                resolved_at="2026-03-03T10:00:00+00:00",
                resolution_note="done",
            ),
            "2026-03-03T10:00:00+00:00",
        ),
        (
            "cccccccc-3333-4333-8333-000000000003",
            "retrycap",
            "this is not json",
            "2026-03-04T10:00:00+00:00",
        ),
        (
            "dddddddd-4444-4444-8444-000000000004",
            "outcome",
            json.dumps(["not", "an", "object"]),
            "2026-03-05T10:00:00+00:00",
        ),
        ("eeeeeeee-5555-4555-8555-000000000005", "retrycap", "", "2026-03-06T10:00:00+00:00"),
    ]
    _sql(
        home,
        [
            (
                "INSERT INTO business_work_order_artifacts"
                " (work_order_id, kind, instance_key, content, created_at, updated_at)"
                " VALUES (?, 'escalation', ?, ?, ?, ?)",
                (wo, key, content, stamp, stamp),
            )
            for wo, key, content, stamp in rows
        ],
    )


def seed_odd_escalation(home: Path) -> None:
    """A stored field this port does not render (a number as the reason): Python prints it."""
    _sql(
        home,
        [
            (
                "INSERT INTO business_work_order_artifacts"
                " (work_order_id, kind, instance_key, content, created_at, updated_at)"
                " VALUES (?, 'escalation', 'outcome', ?, ?, ?)",
                (
                    "ffffffff-6666-4666-8666-000000000006",
                    json.dumps({"type": "outcome", "status": "unresolved", "reason": 7}),
                    "2026-03-07T10:00:00+00:00",
                    "2026-03-07T10:00:00+00:00",
                ),
            )
        ],
    )


def seed_diagnostics(home: Path) -> None:
    d = home / "state" / "diagnostics"
    d.mkdir(parents=True)

    def line(ts, category, **extra):
        return json.dumps({"ts": ts, "category": category, "source": "s", **extra})

    (d / "token-capture.jsonl").write_text(
        "\n".join(
            [
                line("2026-04-01T00:00:03+00:00", "failure", details={"m": "caf\u00e9"}),
                line("2026-04-01T00:00:01+00:00", "anomaly"),
                "",
                "   ",
                line("2026-04-01T00:00:03+00:00", "failure", n=2),
                "{ not json",
                line("2026-04-01T00:00:09+00:00", "performance"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (d / "cwd-resolver.jsonl").write_text(
        line("2026-04-01T00:00:05+00:00", "failure", duration_ms=1.5, big=10**20)
        + "\n"
        + json.dumps(["a", "list"])
        + "\n",
        encoding="utf-8",
    )
    (d / "notes.txt").write_text("not a log\n", encoding="utf-8")
    (d / "empty.jsonl").write_text("", encoding="utf-8")


def seed_diagnostics_bad_ts(home: Path) -> None:
    d = home / "state" / "diagnostics"
    d.mkdir(parents=True)
    (d / "a.jsonl").write_text(
        json.dumps({"ts": 5, "category": "failure"})
        + "\n"
        + json.dumps({"ts": "2026", "category": "failure"})
        + "\n",
        encoding="utf-8",
    )


def seed_none(home: Path) -> None:
    return None


def seed_backup_dirs(home: Path) -> None:
    """`bk-ready` holds a database and a manifest; `bk-partial` only a manifest."""
    ready = home / "bk-ready"
    ready.mkdir()
    (ready / "studio.db").write_bytes(b"x")
    (ready / "backup-manifest.json").write_text("{}", encoding="utf-8")
    partial = home / "bk-partial"
    partial.mkdir()
    (partial / "backup-manifest.json").write_text("{}", encoding="utf-8")


@dataclass
class Case:
    name: str
    args: list[str]
    seed: Callable[[Path], None] = seed_none
    env: dict[str, str] = field(default_factory=dict)
    #: True: `ds-rs ds` must decline (78, silent, nothing written) and Python answers alone.
    decline: bool = False
    #: Pass `--home <home>` in front of `args`.
    with_home: bool = True
    #: Without `--home`: name the home by DREAM_STUDIO_HOME (else no home is named at all).
    env_home: bool = False


WO1 = "aaaaaaaa-1111-4111-8111-000000000001"
WO2 = "bbbbbbbb-2222-4222-8222-000000000002"
SOURCE_ENV = {"DREAM_STUDIO_SOURCE_ROOT": str(REPO_ROOT)}


def _ds_in(home: Path, *words: str) -> None:
    done = _ds(command_line(home, words), home, DS_FORCE_PYTHON="1")
    assert done.returncode == 0, done.stderr.decode(errors="replace")


def seed_files(home: Path) -> None:
    _ds_in(home, "files", "write", "notes", "--content", "one")
    _ds_in(home, "files", "write", "notes", "--content", "two \u2014 caf\u00e9\nsecond")
    _ds_in(
        home,
        *["files", "write", "scoped", "--content", "x", "--project-id", "p1"],
        *["--category", "handoff", "--work-order", "WO-1"],
    )
    for name in ("plain", "plain.txt"):
        (home / name).write_text("file body\n", encoding="utf-8", newline="")


#: `repair` runs Python's whole doctor, which asks `gh` and `git` about main: with neither on PATH
#: both implementations answer at once.
NO_GH = {"PATH": str(Path(sys.executable).parent)}

PREFIX_CASES = [
    # --- config ---
    Case("config show, empty", ["config", "show"]),
    Case("config show, rows", ["config", "show"], seed_config),
    Case(
        "config set then nothing else",
        ["config", "set", "eval.friction_threshold", "5"],
        seed_config,
    ),
    Case(
        "config set, new key, unicode",
        ["config", "set", "k.new", "caf\u00e9 \U0001f600"],
        seed_config,
    ),
    Case("config set, empty value", ["config", "set", "k.empty", ""]),
    Case(
        "config set, abbreviated flag is argparse's", ["config", "set", "--ke", "x"], decline=True
    ),
    Case("config set, missing value is a usage error", ["config", "set", "only-key"], decline=True),
    Case("config show, extra word is a usage error", ["config", "show", "extra"], decline=True),
    Case("config show, -h", ["config", "show", "-h"], decline=True),
    Case(
        "config show, home named by the environment",
        ["config", "show"],
        seed_config,
        with_home=False,
        env_home=True,
    ),
    Case("config show, no home named at all", ["config", "show"], decline=True, with_home=False),
    # --- diagnostics ---
    Case("diagnostics list, no directory", ["diagnostics", "list"]),
    Case("diagnostics list", ["diagnostics", "list"], seed_diagnostics),
    Case("diagnostics list --limit", ["diagnostics", "list", "--limit", "2"], seed_diagnostics),
    Case("diagnostics list --limit=0", ["diagnostics", "list", "--limit=0"], seed_diagnostics),
    Case(
        "diagnostics list --source", ["diagnostics", "list", "--source", "token"], seed_diagnostics
    ),
    Case(
        "diagnostics list --source, nothing matches",
        ["diagnostics", "list", "--source", "zzz"],
        seed_diagnostics,
    ),
    Case(
        "diagnostics list --category",
        ["diagnostics", "list", "--category", "failure"],
        seed_diagnostics,
    ),
    Case(
        "diagnostics list, all filters",
        ["diagnostics", "list", "--source", "c", "--category", "failure", "--limit", "1"],
        seed_diagnostics,
    ),
    Case(
        "diagnostics list, a ts that is not text",
        ["diagnostics", "list"],
        seed_diagnostics_bad_ts,
        decline=True,
    ),
    Case(
        "diagnostics list, bad category is a usage error",
        ["diagnostics", "list", "--category", "bogus"],
        decline=True,
    ),
    Case(
        "diagnostics list, negative limit", ["diagnostics", "list", "--limit", "-1"], decline=True
    ),
    Case("diagnostics list, abbreviation", ["diagnostics", "list", "--lim", "2"], decline=True),
    Case("diagnostics clear", ["diagnostics", "clear"], seed_diagnostics),
    Case(
        "diagnostics clear --source",
        ["diagnostics", "clear", "--source", "token"],
        seed_diagnostics,
    ),
    Case("diagnostics clear, no directory", ["diagnostics", "clear"]),
    Case(
        "diagnostics clear, a flag it does not have",
        ["diagnostics", "clear", "--all"],
        decline=True,
    ),
    # --- escalation ---
    Case("escalation list, none", ["escalation", "list"]),
    Case("escalation list", ["escalation", "list"], seed_escalations),
    Case("escalation list --all", ["escalation", "list", "--all"], seed_escalations),
    Case("escalation list --json", ["escalation", "list", "--json"], seed_escalations),
    Case(
        "escalation list --all --json", ["escalation", "list", "--json", "--all"], seed_escalations
    ),
    Case(
        "escalation list, a field Python prints as it is",
        ["escalation", "list"],
        seed_odd_escalation,
        decline=True,
    ),
    Case("escalation list, bad flag", ["escalation", "list", "--nope"], decline=True),
    Case("escalation status", ["escalation", "status", WO1], seed_escalations),
    Case("escalation status --json", ["escalation", "status", WO2, "--json"], seed_escalations),
    Case(
        "escalation status, malformed row",
        ["escalation", "status", "cccccccc-3333-4333-8333-000000000003"],
        seed_escalations,
    ),
    Case("escalation status, none", ["escalation", "status", "no-such-wo"], seed_escalations),
    Case(
        "escalation status, none --json",
        ["escalation", "status", "no-such-wo", "--json"],
        seed_escalations,
    ),
    Case("escalation status, no id is a usage error", ["escalation", "status"], decline=True),
    Case("escalation resolve", ["escalation", "resolve", WO1], seed_escalations),
    Case(
        "escalation resolve --type",
        ["escalation", "resolve", WO1, "--type", "outcome"],
        seed_escalations,
    ),
    Case(
        "escalation resolve --note --json",
        ["escalation", "resolve", WO1, "--note", "fixed by hand \u2014 caf\u00e9", "--json"],
        seed_escalations,
    ),
    Case("escalation resolve, already resolved", ["escalation", "resolve", WO2], seed_escalations),
    Case(
        "escalation resolve, malformed row",
        ["escalation", "resolve", "cccccccc-3333-4333-8333-000000000003"],
        seed_escalations,
    ),
    Case(
        "escalation resolve, not found", ["escalation", "resolve", "no-such-wo"], seed_escalations
    ),
    Case(
        "escalation resolve, not found --type",
        ["escalation", "resolve", "no-such-wo", "--type", "retrycap"],
        seed_escalations,
    ),
    Case(
        "escalation resolve, not found --json",
        ["escalation", "resolve", "no-such-wo", "--json"],
        seed_escalations,
    ),
    Case(
        "escalation resolve, bad --type is a usage error",
        ["escalation", "resolve", WO1, "--type", "other"],
        seed_escalations,
        decline=True,
    ),
    # --- restore-check and backup (the plan) ---
    Case(
        "restore-check, ready backup",
        ["restore-check", "--backup-path", "{HOME}/bk-ready"],
        seed_backup_dirs,
    ),
    Case(
        "restore-check, partial backup",
        ["restore-check", "--backup-path={HOME}/bk-partial"],
        seed_backup_dirs,
    ),
    Case(
        "restore-check, nothing there",
        ["restore-check", "--backup-path", "{HOME}/not/there/../here"],
    ),
    Case(
        "restore-check, no --home is a RuntimeError in Python",
        ["restore-check", "--backup-path", "x"],
        decline=True,
        with_home=False,
    ),
    Case("restore-check, --backup-path is required", ["restore-check"], decline=True),
    Case("backup, plan", ["backup"], seed_backup_dirs),
    Case("backup, plan into a directory", ["backup", "--backup-dir", "{HOME}/elsewhere"]),
    Case("backup, no authority yet", ["backup", "--backup-dir={HOME}/x/../y"]),
    # `backup --execute` writes ids and times of the clock: test_ds_rust_routing_install.py runs it
    # on one directory through both implementations.
    Case("backup, --backup-dir needs a value", ["backup", "--backup-dir"], decline=True),
    Case("restore, dry run", ["restore", "{HOME}/bk-ready"], seed_backup_dirs),
    Case("restore, nothing there", ["restore", "--force", "{HOME}/not/there"]),
    Case("restore, the backup is required", ["restore"], decline=True),
    Case("restore, an abbreviation", ["restore", "--exec", "{HOME}/bk-ready"], decline=True),
    Case("backup, no --home", ["backup"], decline=True, with_home=False),
    # --- files ---
    Case("files list, nothing yet", ["files", "list"]),
    Case("files list", ["files", "list"], seed_files),
    Case(
        "files list, filters",
        ["files", "list", "--category", "handoff", "--project-id=p1"],
        seed_files,
    ),
    Case("files list, work order", ["files", "list", "--work-order", "WO-1"], seed_files),
    Case("files read, latest", ["files", "read", "notes"], seed_files),
    Case("files read, a version", ["files", "read", "notes", "--version", "1"], seed_files),
    Case(
        "files read, scoped to a project",
        ["files", "read", "scoped", "--project-id", "p1"],
        seed_files,
    ),
    Case("files read, no such file", ["files", "read", "nothing"], seed_files),
    Case("files write, content", ["files", "write", "n/ote", "--content", "caf\u00e9"], seed_files),
    Case(
        "files write, a new version", ["files", "write", "notes", "--content", "three"], seed_files
    ),
    Case("files write, empty content is refused", ["files", "write", "n", "--content", ""]),
    Case(
        "files write, empty content allowed",
        ["files", "write", "n", "--content", "", "--allow-empty"],
    ),
    Case("files add", ["files", "add", "{HOME}/plain", "--category", "release"], seed_files),
    Case("files add, not a file", ["files", "add", "{HOME}/nothing"], seed_files),
    Case("files write, standard input is Python's", ["files", "write", "n"], decline=True),
    Case(
        "files write, a name with an extension is Python's",
        ["files", "write", "a.md", "--content", "x"],
        decline=True,
    ),
    Case(
        "files add, a file name with an extension is Python's",
        ["files", "add", "{HOME}/plain.txt"],
        seed_files,
        decline=True,
    ),
    Case(
        "files list, abbreviated option is argparse's",
        ["files", "list", "--categ", "handoff"],
        decline=True,
    ),
    Case(
        "files list, unknown category is a usage error",
        ["files", "list", "--category", "nope"],
        decline=True,
    ),
    Case(
        "files read, negative version is Python's",
        ["files", "read", "notes", "--version", "-1"],
        decline=True,
    ),
    Case("files, no home at all", ["files", "list"], decline=True, with_home=False),
    # --- update and repair (install_checks/test_ds_rust_routing_install.py has the rest) ---
    Case("update --dry-run", ["update", "--dry-run"], env=SOURCE_ENV),
    Case("update, no source root named", ["update", "--dry-run"], decline=True),
    Case("repair", ["repair"], env=NO_GH),
    Case("repair, a stray word is a usage error", ["repair", "x"], env=NO_GH, decline=True),
    # --- status ---
    Case("status", ["status"], env=SOURCE_ENV),
    Case("status, source root is Python's code root", ["status"], decline=True),
    Case("status, extra word is a usage error", ["status", "x"], env=SOURCE_ENV, decline=True),
]


def _case_line(case: Case, home: Path) -> list[str]:
    args = [a.replace("{HOME}", str(home)) for a in case.args]
    return ([*["--home", str(home)]] if case.with_home else []) + args


def _prefix_snapshot(home: Path) -> dict:
    """What a command may have written, under the normalizer."""
    out: dict = {"left": left_behind(home)}
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        for table, order in (
            ("business_work_order_artifacts", "work_order_id, kind, instance_key"),
            ("ds_config", "key"),
        ):
            out[table] = [
                [prefix_normalize(str(c), home) for c in row]
                for row in conn.execute(f"SELECT * FROM {table} ORDER BY {order}")
            ]
    files_db = home / "state" / "files.db"
    if files_db.exists():
        with sqlite3.connect(files_db) as conn:
            out["files_db"] = [
                [prefix_normalize(str(c), home) for c in row]
                for row in conn.execute("SELECT * FROM ds_files ORDER BY name, version")
            ]
    else:
        out["files_db"] = "absent"
    diagnostics = home / "state" / "diagnostics"
    out["diagnostics"] = (
        {p.name: p.read_bytes().decode("utf-8", "replace") for p in sorted(diagnostics.glob("*"))}
        if diagnostics.is_dir()
        else None
    )
    return out


def _run_pair(tmp_path: Path, case: Case, rs_bin: Path, *, tag: str = ""):
    py_home = make_home(tmp_path, f"py{tag}", {})
    rs_home = make_home(tmp_path, f"rs{tag}", {})
    for home in (py_home, rs_home):
        case.seed(home)
    before = _prefix_snapshot(rs_home)

    def env(home: Path) -> dict[str, str]:
        extra = dict(case.env)
        if case.env_home:
            extra["DREAM_STUDIO_HOME"] = str(home)
        return _env(home, **extra)

    expected = subprocess.run(
        [sys.executable, str(DS_PY), *_case_line(case, py_home)],
        env={**env(py_home), "DS_FORCE_PYTHON": "1"},
        capture_output=True,
        timeout=300,
        check=False,
    )
    got = subprocess.run(
        [str(rs_bin), "ds", *_case_line(case, rs_home)],
        env=env(rs_home),
        capture_output=True,
        timeout=300,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    return py_home, rs_home, before, expected, got


def compare_case(tmp_path: Path, case: Case, rs_bin: Path) -> None:
    py_home, rs_home, before, expected, got = _run_pair(tmp_path, case, rs_bin)

    def seen(proc, home, stream):
        return prefix_normalize(getattr(proc, stream).decode("utf-8", "replace"), home)

    if case.decline:
        assert got.returncode == ds_route.NOT_ROUTED, (got.returncode, got.stdout, got.stderr)
        assert got.stdout == b"" and got.stderr == b"", "a declining ds-rs must print nothing"
        assert _prefix_snapshot(rs_home) == before, "a declining ds-rs must write nothing"
        return
    assert got.returncode != ds_route.NOT_ROUTED, got.stderr.decode(errors="replace")
    assert seen(got, rs_home, "stdout") == seen(expected, py_home, "stdout")
    assert seen(got, rs_home, "stderr") == seen(expected, py_home, "stderr")
    assert got.returncode == expected.returncode
    assert _prefix_snapshot(rs_home) == _prefix_snapshot(py_home)


@pytest.mark.parametrize("case", PREFIX_CASES, ids=lambda c: c.name)
def test_a_routed_prefix_command_answers_as_python_does(tmp_path, real_rs, case):
    compare_case(tmp_path, case, real_rs)


def test_the_two_prefix_lists_agree(real_rs):
    listed = subprocess.run(
        [str(real_rs), "ds", "--prefix-routes"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout
    assert {tuple(r) for r in json.loads(listed)} == set(ds_route.ROUTED_ARGS)


def test_every_prefix_command_has_an_answered_and_a_declined_case():
    for prefix in sorted(ds_route.ROUTED_ARGS):
        cases = [c for c in PREFIX_CASES if tuple(c.args[: len(prefix)]) == prefix]
        assert any(not c.decline for c in cases), f"{prefix}: no answered case"
        assert any(c.decline for c in cases), f"{prefix}: no declined case"


def test_a_prefix_command_through_the_launcher_runs_rust(tmp_path, real_rs):
    """`ds.py` itself: the binary is called (a recording wrapper proves it) with the whole line."""
    case = Case("show", ["config", "show"])
    py_home = make_home(tmp_path, "py", {})
    rs_home = make_home(tmp_path, "rs", {})
    seed_config(py_home)
    seed_config(rs_home)
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    expected = _ds(_case_line(case, py_home), py_home, DS_FORCE_PYTHON="1")
    routed = _ds(_case_line(case, rs_home), rs_home, DS_RS_BIN=str(wrapper))
    assert len(log.read_text().splitlines()) == 1, "the launcher did not call the Rust binary"
    assert prefix_normalize(routed.stdout.decode(), rs_home) == prefix_normalize(
        expected.stdout.decode(), py_home
    )
    assert routed.returncode == expected.returncode == 0


def test_a_declined_prefix_command_is_answered_by_python_through_the_launcher(tmp_path, real_rs):
    home = make_home(tmp_path, "h", {})
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    line = ["--home", str(home), "config", "show", "-h"]
    routed = _ds(line, home, DS_RS_BIN=str(wrapper))
    forced = _ds(line, home, DS_FORCE_PYTHON="1")
    assert log.exists(), "Rust was asked first"
    assert (routed.stdout, routed.returncode) == (forced.stdout, forced.returncode)
    assert b"usage" in routed.stdout.lower() and routed.returncode == 0


def test_a_changed_prefix_answer_is_caught(tmp_path, real_rs):
    """Mutation check: a binary that prints one extra line fails the comparison."""
    mutant, _log = recording_wrapper(tmp_path, real_rs, mutate=True)
    with pytest.raises(AssertionError):
        compare_case(tmp_path, Case("show", ["config", "show"], seed_config), mutant)


def test_which_impl_names_the_prefix_route(tmp_path, real_rs, monkeypatch):
    monkeypatch.setenv("DS_RS_BIN", str(real_rs))
    monkeypatch.delenv("DS_FORCE_PYTHON", raising=False)
    said = ds_route.resolve(["--home", str(tmp_path), "escalation", "resolve", WO1, "--json"])
    assert said["implementation"] == "rust" and said["command"] == "escalation resolve"
    # `--home` is carried only in front of the command, and once: argparse decides the rest.
    twice = ds_route.resolve(["--home", "a", "--home", "b", "config", "show"])
    assert twice["implementation"] == "python"
