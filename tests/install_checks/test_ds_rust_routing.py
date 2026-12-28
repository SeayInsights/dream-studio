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
import re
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


#: The spool commands this file checks against an inbox; the read-only queries have their own
#: file (`test_ds_rust_query_routing.py`) because they need a seeded authority, not an inbox.
SPOOL_COMMANDS = sorted(ds_route.ROUTED - set(ds_route.QUERY_SHAPES))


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


# ---------------------------------------------------------------------------
# Command prefixes (`ds_route.ROUTED_ARGS`): `ds-rs ds` parses their arguments itself.
#
# Every case runs the same line through Python (forced) and through `ds-rs ds` on two identical
# homes. An ANSWERED case must agree on stdout, stderr, the exit code and on what is left in the
# authority, the spool and the diagnostics directory. A DECLINED case must make `ds-rs ds` exit 78
# with nothing printed and nothing written, and Python must then answer by itself.
#
# THE NORMALIZER (the only tolerance, applied to both sides alike): the two homes sit at
# different paths and the commands stamp the clock, so `normalize` replaces the home path (also
# JSON-escaped) with <HOME>, ISO-8601 instants with <TS>, SQLite `datetime('now')` text with
# <TS>, `strftime('%Y%m%dT%H%M%SZ')` slugs with <SLUG>, and uuid4s with <UUID>. It rewrites nothing else: `test_the_normalizer_hides_only_what_it_names`
# proves a different status, count or name still differs.
# ---------------------------------------------------------------------------

_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:\+00:00|Z)")
_SQLITE_NOW = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
_SLUG = re.compile(r"\d{8}T\d{6}Z")
_ID8 = re.compile(r"(?m)^[0-9a-f]{8}  ")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def normalize(text: str, *homes: Path) -> str:
    for home in homes:
        shown = str(home.resolve())
        text = text.replace(shown, "<HOME>").replace(json.dumps(shown)[1:-1], "<HOME>")
    text = _ISO.sub("<TS>", text)
    text = _SQLITE_NOW.sub("<TS>", text)
    text = _SLUG.sub("<SLUG>", text)
    text = _ID8.sub("<ID8>  ", text)
    return _UUID.sub("<UUID>", text)


def test_the_normalizer_hides_only_what_it_names(tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    a = f'{{"p": "{home}", "at": "2026-01-02T03:04:05.123456+00:00", "n": 1}}'
    b = f'{{"p": "{home}", "at": "2027-09-09T09:09:09+00:00", "n": 1}}'
    assert normalize(a, home) == normalize(b, home)
    assert normalize(a, home) != normalize(a.replace('"n": 1', '"n": 2'), home)
    assert normalize("resolved", home) != normalize("unresolved", home)
    assert normalize("2026-01-02 03:04:05", home) == "<TS>"
    assert normalize("backup-20260102T030405Z", home) == "backup-<SLUG>"
    assert normalize("backup-20260102T030405", home) == "backup-20260102T030405"
    # A uuid's first eight characters count only as a line's first column (`ds files list`).
    assert normalize("59fa8c46  blank\nx 59fa8c46  y\n59fa8c46 z", home) == (
        "<ID8>  blank\nx 59fa8c46  y\n59fa8c46 z"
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
    Case(
        "backup --execute writes a manifest Rust does not build",
        ["backup", "--execute"],
        decline=True,
    ),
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
    # --- status ---
    Case("status", ["status"], env=SOURCE_ENV),
    Case("status, source root is Python's code root", ["status"], decline=True),
    Case("status, extra word is a usage error", ["status", "x"], env=SOURCE_ENV, decline=True),
]


def _case_line(case: Case, home: Path) -> list[str]:
    args = [a.replace("{HOME}", str(home)) for a in case.args]
    return ([*["--home", str(home)]] if case.with_home else []) + args


def _snapshot(home: Path) -> dict:
    """What a command may have written, under the normalizer."""
    out: dict = {"left": left_behind(home)}
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        for table, order in (
            ("business_work_order_artifacts", "work_order_id, kind, instance_key"),
            ("ds_config", "key"),
        ):
            out[table] = [
                [normalize(str(c), home) for c in row]
                for row in conn.execute(f"SELECT * FROM {table} ORDER BY {order}")
            ]
    files_db = home / "state" / "files.db"
    if files_db.exists():
        with sqlite3.connect(files_db) as conn:
            out["files_db"] = [
                [normalize(str(c), home) for c in row]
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
    before = _snapshot(rs_home)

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
        return normalize(getattr(proc, stream).decode("utf-8", "replace"), home)

    if case.decline:
        assert got.returncode == ds_route.NOT_ROUTED, (got.returncode, got.stdout, got.stderr)
        assert got.stdout == b"" and got.stderr == b"", "a declining ds-rs must print nothing"
        assert _snapshot(rs_home) == before, "a declining ds-rs must write nothing"
        return
    assert got.returncode != ds_route.NOT_ROUTED, got.stderr.decode(errors="replace")
    assert seen(got, rs_home, "stdout") == seen(expected, py_home, "stdout")
    assert seen(got, rs_home, "stderr") == seen(expected, py_home, "stderr")
    assert got.returncode == expected.returncode
    assert _snapshot(rs_home) == _snapshot(py_home)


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
    assert normalize(routed.stdout.decode(), rs_home) == normalize(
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
