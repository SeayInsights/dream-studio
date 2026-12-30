"""The `ds` router (interfaces/cli/ds_route.py): when a command goes to Rust and when it never does.

These tests need no Rust build: `DS_RS_BIN` names a stub that records how it was called. The
tests that run the real binary against Python are tests/install_checks/test_ds_rust_routing.py.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from interfaces.cli import ds_route

REPO_ROOT = Path(__file__).resolve().parents[2]
DS_PY = REPO_ROOT / "interfaces" / "cli" / "ds.py"
ROUTED_LINE = ["--home", "H", "spool", "ingest"]


@pytest.fixture
def stub(tmp_path, monkeypatch):
    """A `ds-rs` that logs its arguments and exits with STUB_EXIT; DS_RS_BIN names it."""
    log = tmp_path / "calls.log"
    if os.name == "nt":
        path = tmp_path / "stub-rs.cmd"
        path.write_text(
            '@echo off\r\necho %*>> "%STUB_LOG%"\r\necho from-rust\r\nexit /b %STUB_EXIT%\r\n'
        )
    else:
        path = tmp_path / "stub-rs"
        path.write_text('#!/bin/sh\necho "$@" >> "$STUB_LOG"\necho from-rust\nexit $STUB_EXIT\n')
        path.chmod(0o755)
    monkeypatch.setenv("DS_RS_BIN", str(path))
    monkeypatch.setenv("STUB_LOG", str(log))
    monkeypatch.setenv("STUB_EXIT", "0")
    monkeypatch.delenv("DS_FORCE_PYTHON", raising=False)
    return log


def calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def test_a_listed_command_goes_to_rust_and_returns_its_exit_code(stub, monkeypatch, capfd):
    monkeypatch.setenv("STUB_EXIT", "1")
    assert ds_route.route(ROUTED_LINE) == 1
    assert "from-rust" in capfd.readouterr().out
    assert calls(stub) == ["ds --home H spool ingest"]


def test_an_unlisted_command_falls_back_to_python(stub):
    for line in (
        ["version"],
        ["spool", "archive"],
        ["spool", "ingest", "extra"],
        ["doctor"],
        [],
        # `projection list` and `projection status NAME` are listed; these are not.
        ["projection"],
        ["projection", "list", "extra"],
        ["projection", "status"],
        ["projection", "status", "a", "b"],
        ["projection", "rebuild", "x"],
        ["projection", "dead-letter", "list"],
        ["projection", "daemon", "status"],
        ["analyze", "aggregate"],
    ):
        assert ds_route.route(line) is None, line
    assert calls(stub) == [], "an unlisted command must not even start the Rust binary"


def test_a_name_entry_matches_any_one_word(stub):
    assert ds_route.is_routed(("projection", "status", "work_order_projection"))
    assert ds_route.is_routed(("projection", "status", ""))
    assert not ds_route.is_routed(("projection", "status"))
    assert not ds_route.is_routed(("projection", "status", "a", "b"))
    assert not ds_route.is_routed(("projection", "other", "a"))
    assert ds_route.route(["--home", "H", "projection", "status", "x"]) == 0
    assert ds_route.route(["--home", "H", "projection", "list"]) == 0
    assert calls(stub) == ["ds --home H projection status x", "ds --home H projection list"]


def test_a_flag_the_router_does_not_carry_falls_back_to_python(stub):
    for line in (
        ["--debug", "spool", "ingest"],
        ["--source-root", "x", "spool", "ingest"],
        ["spool", "ingest", "-h"],
        ["--home", "A", "--home", "B", "spool", "ingest"],
        ["spool", "ingest", "--home"],
    ):
        assert ds_route.route(line) is None, line
    assert calls(stub) == []


def test_ds_force_python_forces_python_for_a_listed_command(stub, monkeypatch):
    monkeypatch.setenv("DS_FORCE_PYTHON", "1")
    assert ds_route.route(ROUTED_LINE) is None
    assert calls(stub) == []
    monkeypatch.setenv("DS_FORCE_PYTHON", "0")
    assert ds_route.route(ROUTED_LINE) == 0, "only a true value forces Python"


@pytest.mark.parametrize("code", ds_route.FALLBACK_CODES)
def test_a_binary_that_declines_leaves_the_command_to_python(stub, monkeypatch, capfd, code):
    # 78: Rust looked and only Python can answer. 2: a binary too old to know `ds`.
    monkeypatch.setenv("STUB_EXIT", str(code))
    assert ds_route.route(ROUTED_LINE) is None
    assert len(calls(stub)) == 1


def test_no_binary_is_python(monkeypatch, tmp_path):
    monkeypatch.delenv("DS_RS_BIN", raising=False)
    monkeypatch.delenv("DREAM_STUDIO_HOME", raising=False)
    monkeypatch.setattr(ds_route, "_BINARY", "ds-rs-that-does-not-exist")
    assert ds_route.route(["--home", str(tmp_path), "spool", "ingest"]) is None


def test_a_named_binary_that_is_missing_is_python_and_says_so(monkeypatch, tmp_path):
    monkeypatch.setenv("DS_RS_BIN", str(tmp_path / "nope"))
    report = ds_route.resolve(ROUTED_LINE)
    assert report["implementation"] == "python"
    assert "not a file" in report["reason"]
    assert ds_route.route(ROUTED_LINE) is None


def test_the_binary_is_found_in_the_homes_bin(monkeypatch, tmp_path):
    monkeypatch.delenv("DS_RS_BIN", raising=False)
    (tmp_path / "bin").mkdir()
    binary = tmp_path / "bin" / ds_route._BINARY
    binary.write_bytes(b"")
    report = ds_route.resolve(["--home", str(tmp_path), "spool", "ingest"])
    assert report["implementation"] == "rust" and report["binary"] == str(binary)


def test_which_impl_says_what_would_run_and_runs_nothing(stub, capsys):
    assert ds_route.route(["--which-impl", *ROUTED_LINE]) == 0
    said = json.loads(capsys.readouterr().out)
    assert said["implementation"] == "rust" and said["command"] == "spool ingest"
    assert ds_route.route(["--which-impl", "version"]) == 0
    said = json.loads(capsys.readouterr().out)
    assert said["implementation"] == "python" and "not on the routed list" in said["reason"]
    assert calls(stub) == []


def test_which_impl_through_the_real_entry_point(stub, tmp_path):
    """`python ds.py --which-impl ...` answers before the command tree is imported."""
    env = {**os.environ, "DS_FORCE_PYTHON": "1"}
    done = subprocess.run(
        [sys.executable, str(DS_PY), "--which-impl", *ROUTED_LINE],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    said = json.loads(done.stdout)
    assert said["implementation"] == "python" and "DS_FORCE_PYTHON" in said["reason"]


def test_every_entry_point_makes_the_same_call():
    """A fourth way into `ds` that skipped the router would be a command that never routes."""
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'ds = "interfaces.cli.ds_route:main"' in pyproject
    entry = (REPO_ROOT / "interfaces" / "cli" / "ds_entry.py").read_text(encoding="utf-8")
    assert "from interfaces.cli.ds_route import main" in entry
    script = (REPO_ROOT / "interfaces" / "cli" / "ds.py").read_text(encoding="utf-8")
    assert "from interfaces.cli.ds_route import route" in script


def test_the_router_imports_nothing_from_dream_studio():
    """It runs before the command tree is imported; a Dream Studio import would pay for it."""
    source = (REPO_ROOT / "interfaces" / "cli" / "ds_route.py").read_text(encoding="utf-8")
    for line in source.splitlines():
        if line.startswith(("import ", "from ")) and "__future__" not in line:
            assert not line.startswith(("from core", "from interfaces", "import core")), line


PREFIX_LINE = ["--home", "H", "escalation", "resolve", "WO", "--type", "outcome", "--json"]


def test_a_prefix_command_hands_the_whole_line_to_rust(stub, monkeypatch):
    """`ROUTED_ARGS` entries take their own options: the router forwards every word as given."""
    monkeypatch.setenv("STUB_EXIT", "1")
    assert ds_route.route(PREFIX_LINE) == 1
    assert calls(stub) == ["ds " + " ".join(PREFIX_LINE)]
    assert ds_route.route(["--home=H", "config", "show"]) == 1
    assert ds_route.route(["status"]) == 1


def test_a_prefix_command_that_rust_declines_goes_to_python(stub, monkeypatch):
    for code in ds_route.FALLBACK_CODES:
        monkeypatch.setenv("STUB_EXIT", str(code))
        assert ds_route.route(PREFIX_LINE) is None
    assert len(calls(stub)) == len(ds_route.FALLBACK_CODES)


def test_a_prefix_command_respects_ds_force_python(stub, monkeypatch):
    monkeypatch.setenv("DS_FORCE_PYTHON", "1")
    assert ds_route.route(PREFIX_LINE) is None
    assert calls(stub) == []


def test_only_a_leading_home_is_carried_to_a_prefix_command(stub):
    # Global options belong in front of the command; two of them, or a different global option,
    # are for argparse to rule on.
    for line in (
        ["--home", "A", "--home", "B", "config", "show"],
        ["--debug", "config", "show"],
        ["--source-root", "x", "config", "show"],
        ["config"],
        ["escalation"],
        ["--home"],
    ):
        assert ds_route.route(line) is None, line
    assert calls(stub) == []


def test_which_impl_names_a_prefix_command(stub, capsys):
    assert ds_route.route(["--which-impl", *PREFIX_LINE]) == 0
    said = json.loads(capsys.readouterr().out)
    assert said["implementation"] == "rust" and said["command"] == "escalation resolve"
    assert calls(stub) == []


# --- the read-only queries (QUERY_SHAPES): exact spellings only -----------------------------

WO = "00000001-0000-4000-8000-000000000001"


@pytest.mark.parametrize(
    "line, home, words",
    [
        (["work-order", "list"], None, ("work-order", "list")),
        (
            ["--home", "H", "work-order", "list", "--status", "created"],
            "H",
            ("work-order", "list"),
        ),
        (
            ["--home=H", "work-order", "list", "--project=P", "--status", "created"],
            "H",
            ("work-order", "list"),
        ),
        (["work-order", "tasks", WO], None, ("work-order", "tasks")),
        (["work-order", "tasks", "-v", WO], None, ("work-order", "tasks")),
        (["work-order", "tasks", WO, "--verbose"], None, ("work-order", "tasks")),
        (["work-order", "show", WO], None, ("work-order", "show")),
        (["task", "list", WO, "-v"], None, ("task", "list")),
        (["project", "list"], None, ("project", "list")),
        (
            ["project", "list", "--include-deleted", "--status=paused"],
            None,
            ("project", "list"),
        ),
        (["project", "status", "P"], None, ("project", "status")),
        (["project", "next", "P"], None, ("project", "next")),
        (["milestone", "list", "P"], None, ("milestone", "list")),
        (["client", "list", "--include-archived"], None, ("client", "list")),
        (["client", "show", "c"], None, ("client", "show")),
        (["profile", "list"], None, ("profile", "list")),
        (["--home", "H", "profile", "show"], "H", ("profile", "show")),
        (["design-brief", "show", "P"], None, ("design-brief", "show")),
    ],
)
def test_a_query_line_in_an_exact_spelling_is_routed(stub, line, home, words):
    assert ds_route._query_words(line) == (home, words)
    assert ds_route.route(line) == 0
    assert calls(stub) == [" ".join(["ds", *line])]


@pytest.mark.parametrize(
    "line",
    [
        ["work-order", "list", "--proj", "P"],  # an abbreviation argparse would accept
        ["work-order", "list", "--status", "a", "--status", "b"],  # repeated
        ["work-order", "list", "--status"],  # a dangling option
        ["work-order", "list", "--status", "-x"],  # a value that begins with a dash
        ["work-order", "list", WO],  # an operand where there is none
        ["work-order", "tasks"],  # a missing operand
        ["work-order", "tasks", WO, WO],  # one too many
        ["work-order", "tasks", WO, "-vv"],  # a bundled short flag
        ["work-order", "tasks", WO, "--verbose=1"],  # a switch given a value
        ["work-order", "tasks", "--", WO],  # the double dash
        ["work-order", "show", "--graph"],  # an option of the Python command Rust does not carry
        ["work-order", "show", WO, "--project", "P"],
        ["work-order", "list", "--home", "H"],  # Python exits 2: --home belongs before the command
        ["--home", "A", "--home", "B", "work-order", "list"],
        ["--home", "work-order", "list"],  # --home swallowing a command word
        ["--debug", "work-order", "list"],
        ["project", "list", "--client", "C"],  # carried by another query in Python
        ["project", "list", "--by-client"],
        ["project", "list", "--include-deleted=1"],
        ["project", "status"],
        ["project", "next", "P", "Q"],
        ["milestone", "list"],
        ["client", "list", "--include-archive"],
        ["profile", "list", "extra"],
        ["profile", "show", "--home", "H"],
        ["design-brief", "show"],
        ["work-order"],
        ["work-order", "board-state", WO, "--project", "P"],  # a Python command not on the list
    ],
)
def test_a_query_line_in_any_other_spelling_stays_with_python(stub, line):
    assert ds_route._query_words(line) is None
    assert ds_route.route(line) is None
    assert calls(stub) == []


def test_every_query_shape_is_routed_and_nothing_else_carries_operands():
    assert set(ds_route.QUERY_SHAPES) <= ds_route.ROUTED
    assert ("spool", "ingest") in ds_route.ROUTED
    # The older, operand-free check still holds for the spool command.
    assert ds_route._query_words(["spool", "ingest"]) is None


#: Lines the router carries to Rust: `--home` first, then a shaped command in full spellings.
SHAPED_LINES = [
    ["--home", "H", "work-order", "block", "w1", "--reason", "why"],
    ["--home=H", "work-order", "block", "--reason=why", "w1"],
    ["--home", "H", "work-order", "unblock", "w1"],
    ["--home", "H", "work-order", "review", "w1"],
    ["--home", "H", "work-order", "pushed", "w1", "--note", "PR12"],
    ["--home", "H", "work-order", "ci-failed", "--note=run4", "w1"],
    ["--home", "H", "work-order", "set-order", "w1", "10"],
    ["--home", "H", "work-order", "add-dep", "w1", "w2"],
    ["--home", "H", "work-order", "remove-dep", "w1", "w2"],
    ["--home", "H", "work-order", "delete", "w1", "--reason", "wrongrepo"],
    ["--home", "H", "work-order", "affirm-impact", "w1"],
    ["--home", "H", "work-order", "affirm-impact", "--auth", "w1", "--note=x", "--changelog"],
    ["--home", "H", "work-order", "artifact", "w1", "api_contract"],
    ["--home", "H", "work-order", "artifact", "w1", "eval", "--instance", "unit"],
    [
        "--home",
        "H",
        "work-order",
        "carry-over",
        "w1",
        "--task",
        "a",
        "--task=b",
        "--title",
        "T",
        "--reason",
        "r",
    ],
    [
        "--home",
        "H",
        "work-order",
        "amend-boundary",
        "w1",
        "--module-boundary",
        "a/b,c",
        "--reason",
        "x",
    ],
    ["work-order", "unblock", "w1"],
]

#: Lines the router never carries: argparse reads them differently or refuses them.
UNSHAPED_LINES = [
    ["--home", "H", "work-order", "block", "w1", "--rea", "x"],  # abbreviation
    ["--home", "H", "work-order", "block", "w1", "--reason", "a", "--reason", "b"],
    ["--home", "H", "work-order", "block", "w1", "--reason", "-x"],
    ["--home", "H", "work-order", "block", "w1", "--reason"],
    ["--home", "H", "work-order", "block", "w1", "--reason", "x", "--home", "H"],
    ["work-order", "block", "w1", "--reason", "x", "--home", "H"],  # --home after the command
    ["--home", "H", "work-order", "unblock"],  # operand missing
    ["--home", "H", "work-order", "unblock", "w1", "w2"],  # operand extra
    ["--home", "H", "work-order", "unblock", "w1", "--reason", "x"],  # option it does not have
    ["--home", "H", "work-order", "unblock", "-h"],
    ["--home", "H", "work-order", "unblock", "--", "w1"],
    ["--debug", "work-order", "unblock", "w1"],
    ["--home", "H", "work-order", "review", "w1", "--note=x=y", "--note", "z"],
    ["--home", "H", "work-order", "affirm-impact", "w1", "--auth", "--auth"],  # repeated switch
    ["--home", "H", "work-order", "affirm-impact", "w1", "--auth=1"],  # a switch given a value
    ["--home", "H", "work-order", "affirm-impact", "w1", "--chan"],  # abbreviation
    ["--home", "H", "work-order", "artifact", "w1"],  # kind missing
    ["--home", "H", "work-order", "artifact", "w1", "eval", "--instance"],  # dangling
    [
        "--home",
        "H",
        "work-order",
        "carry-over",
        "w1",
        "--task",
        "a",
        "--title",
        "T",
        "--title",
        "U",
    ],  # only --task repeats
    [
        "--home",
        "H",
        "work-order",
        "amend-boundary",
        "w1",
        "--module",
        "a",
        "--reason",
        "x",
    ],  # abbreviation
]


@pytest.mark.parametrize("line", SHAPED_LINES, ids=" ".join)
def test_a_shaped_command_in_full_spellings_goes_to_rust(stub, line):
    assert ds_route.route(line) == 0
    assert calls(stub) == ["ds " + " ".join(line)]


def test_an_empty_option_value_is_a_value(stub):
    assert ds_route.route(["--home", "H", "work-order", "block", "w1", "--reason", ""]) == 0
    assert len(calls(stub)) == 1


@pytest.mark.parametrize("line", UNSHAPED_LINES, ids=" ".join)
def test_a_shaped_command_in_any_other_spelling_falls_back_to_python(stub, line):
    assert ds_route.route(line) is None
    assert calls(stub) == [], "the Rust binary must not even be started"


def test_every_shaped_command_is_routed_and_every_shape_names_a_command():
    assert set(ds_route.COMMAND_SHAPES) <= ds_route.ROUTED
    for words, (operands, with_value, without_value) in ds_route.COMMAND_SHAPES.items():
        assert words[0] == "work-order" and operands in (1, 2)
        assert all(f.startswith("--") for f in (*with_value, *without_value))
    tried = {tuple(line[line.index("work-order") :][:2]) for line in SHAPED_LINES}
    assert tried == set(ds_route.COMMAND_SHAPES), "every shaped command needs a line above"


def test_which_impl_reports_a_shaped_command(stub, capsys):
    assert ds_route.route(["--which-impl", *SHAPED_LINES[0]]) == 0
    said = json.loads(capsys.readouterr().out)
    assert said["implementation"] == "rust" and said["command"] == "work-order block"
    assert ds_route.route(["--which-impl", *UNSHAPED_LINES[0]]) == 0
    said = json.loads(capsys.readouterr().out)
    assert said["implementation"] == "python"
    assert calls(stub) == []


def test_no_verb_is_on_two_routes():
    """The three families answer different lines: a verb claimed twice would be answered by
    whichever Rust module runs first, under a grammar the other never checked."""
    queries, commands, doors = (
        set(ds_route.QUERY_SHAPES),
        set(ds_route.COMMAND_SHAPES),
        set(ds_route.DOOR_COMMANDS),
    )
    assert not queries & commands
    assert not queries & doors
    assert not commands & doors


def test_a_door_line_is_routed_with_its_flags_and_a_query_keeps_its_own_route():
    door = ["--home", "H", "client", "create", "--name", "X"]
    assert ds_route.resolve(door)["command"] == "client create"
    # `client list` is a query: it is the query grammar that decides, not the door's.
    assert ds_route.resolve(["--home", "H", "client", "list"])["command"] == "client list"
    assert ds_route.resolve(["client", "create", "--name", "X"])["implementation"] == "python"
