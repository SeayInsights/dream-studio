"""Which implementation answers a `ds` command: the Rust `ds-rs` binary or this Python CLI.

THE ONE PLACE THE DECISION IS MADE. Every way into `ds` (the installed console script,
`ds_entry.py`, `python interfaces/cli/ds.py`, `python -m interfaces.cli.ds`) calls
`route()` before it imports the command tree, so a routed command pays for this module
(standard library only) and the Rust process, not for the ~125 ms the Python command tree
takes to import. This module imports nothing from Dream Studio.

A command goes to Rust only when ALL of these hold:

1. its words (the arguments with `--home` removed) are exactly one entry of `ROUTED`
   (a `<name>` entry matching any one word in its place);
2. nothing else is on the line: argparse accepts abbreviations, `--flag=value` and any
   order, and a routed command is one whose every accepted spelling Rust answers
   identically, so the only flag the router lets through is `--home` -- except for the
   commands in `COMMAND_SHAPES`, which carry operands and the options listed there, in the
   exact spellings `ds-rs` accepts, and the authority doors (`DOOR_COMMANDS`: `client create
   --name X`, `project register --path D`, ...), which have flags of their own: a line that
   STARTS with `--home DIR` and then names one of them goes to Rust whole, and Rust, which
   reads the grammar exactly (rust/ds-doors/src/cli.rs), declines every spelling it does not
   carry;
3. `DS_FORCE_PYTHON` is not set to a true value;
4. a `ds-rs` binary exists: `DS_RS_BIN`, else one in `<home>/bin`, next to the launcher
   or console script, or next to the interpreter (a venv's `Scripts`/`bin`);
5. the binary accepts the invocation: `ds-rs ds ARGS` exits 78 (`NOT_ROUTED`) before it
   has printed or written anything when the situation is one only Python can answer (for
   spool ingest: no home to resolve, or an authority the creation guard would judge), and
   exit 2 from a binary too old to know the `ds` subcommand. Both fall back to Python.

A second kind of route carries its own arguments (`ROUTED_WITH_ARGUMENTS`: `work-order start ID
--in-sequence`, `work-order create PROJECT --title ...`). The router does not read those arguments:
it checks the two words and that no pack catalog is importable, hands Rust its own code root in
`DS_ROUTER_CODE_ROOT` (the one fact about Python's installation Rust cannot see), and `ds-rs ds`
decides, declining with exit 78 before it reads or writes anything for every spelling and every
situation it does not answer exactly (`rust/ds-cli/src/compat_work_order.rs` lists them).

A third kind, `ROUTED_ARGS`, holds command PREFIXES whose own arguments (options and
positionals) the Rust side parses with Python's exact argparse contract; the router forwards
the whole line (only a leading `--home` is allowed before the command) and `ds-rs ds` declines
with exit 78, before reading or writing anything, every spelling it does not carry exactly.

Anything else is Python exactly as before. `ds --which-impl <command...>` prints which
implementation a command resolves to, and why, without running it.

`ROUTED` must equal the list `ds-rs ds --routes` prints; a test fails when it does not.
Adding a command is three things together: the Rust side (`rust/ds-cli/src/compat.rs`),
this list, and a case in `tests/install_checks/test_ds_rust_routing.py` that runs both
implementations on an isolated home and compares stdout and exit code.

The command and routed counts `rust/CUTOVER.md` and `rust/README.md` state are computed from these tables and the argparse
tree: after changing a route, run `py -m core.gates.cutover_counts --write` (rewrites the figures and the table;
`tests/unit/test_rust_docs_agree.py` fails until you do).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

#: The authority doors: `ds-rs ds` answers a line that starts with `--home DIR` and names one of
#: these, with the flags the command takes (`rust/ds-doors/src/cli.rs` is the grammar and
#: declines anything else). The read verbs the doors also answer (`client list|show`, `profile
#: list|show`, `project list|status`, `milestone list`, `design-brief show`) belong to `QUERY_SHAPES`:
#: no verb is on both lists. `ds-rs ds --routes` lists them; a test fails when the lists differ.
DOOR_COMMANDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("client", "create"),
        ("client", "archive"),
        ("client", "delete"),
        ("client", "attach"),
        ("client", "detach"),
        ("profile", "create"),
        ("profile", "switch"),
        ("project", "register"),
        ("project", "onboard"),
        ("project", "set-active"),
        ("project", "deactivate"),
        ("project", "delete"),
        ("milestone", "create"),
        ("milestone", "close"),
        ("milestone", "delete"),
        ("design-brief", "create"),
        ("design-brief", "lock"),
        ("design-brief", "update"),
        ("design-brief", "set-system"),
        ("task", "set-active"),
        ("task", "active"),
        ("task", "clear-active"),
    }
)

#: Read-only query commands (`rust/ds-queries`): command words -> (operand count, options that
#: take a value, options that take none). A line goes to Rust only in exactly these spellings:
#: `--home` first, the words, then the operands and options in full (`--flag value` or
#: `--flag=value`, none repeated, no value or operand beginning with `-`). `ds-rs` checks the
#: same shapes (`rust/ds-queries/src/args.rs`) and declines the rest.
QUERY_SHAPES: dict[tuple[str, ...], tuple[int, tuple[str, ...], tuple[str, ...]]] = {
    ("work-order", "list"): (0, ("--project", "--status"), ()),
    ("work-order", "tasks"): (1, (), ("--verbose", "-v")),
    ("work-order", "show"): (1, (), ()),
    ("task", "list"): (1, (), ("--verbose", "-v")),
    ("project", "list"): (0, ("--status",), ("--include-deleted",)),
    ("project", "status"): (1, (), ()),
    ("project", "next"): (1, (), ()),
    ("milestone", "list"): (1, (), ()),
    ("client", "list"): (0, (), ("--include-archived",)),
    ("client", "show"): (1, (), ()),
    ("profile", "list"): (0, (), ()),
    ("profile", "show"): (0, (), ()),
    ("design-brief", "show"): (1, (), ()),
}

#: Local reads that take no flag and no operand: the words are the whole line (`--home` aside).
LOCAL_READS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("pulse",),
        ("grader", "profiles"),
        ("eval", "baseline"),
        ("mcp", "token"),
        ("mcp", "client", "list"),
        ("verified-run", "capabilities"),
    }
)

#: The `ds work-order` commands that change the authority and print a document with no id or
#: timestamp in it, and `artifact` (a stored text) (`rust/ds-cli/src/compat_wo.rs`): command words -> (operand count, options
#: that take a value, options that take none). A line goes to Rust only in exactly these
#: spellings: `--home` first, the words, then the operands and options in full (`--flag value`
#: or `--flag=value`, none repeated unless the table writes it `--flag[]`, no value or operand
#: beginning with `-`). `ds-rs` checks the same shapes with the one parser in `rust/ds-queries/src/args.rs` (`rust/ds-cli/src/wo_args.rs`
#: adds the required options and the integer operand of `set-order`), and declines the rest.
COMMAND_SHAPES: dict[tuple[str, ...], tuple[int, tuple[str, ...], tuple[str, ...]]] = {
    ("work-order", "block"): (1, ("--reason",), ()),
    ("work-order", "unblock"): (1, (), ()),
    ("work-order", "review"): (1, ("--note",), ()),
    ("work-order", "pushed"): (1, ("--note",), ()),
    ("work-order", "ci-failed"): (1, ("--note",), ()),
    ("work-order", "set-order"): (2, (), ()),
    ("work-order", "add-dep"): (2, (), ()),
    ("work-order", "remove-dep"): (2, (), ()),
    ("work-order", "delete"): (1, ("--reason",), ()),
    ("work-order", "affirm-impact"): (
        1,
        ("--note",),
        ("--auth", "--contract", "--migration", "--changelog"),
    ),
    ("work-order", "artifact"): (2, ("--instance",), ()),
    ("work-order", "amend-boundary"): (1, ("--module-boundary", "--reason"), ()),
    ("work-order", "carry-over"): (1, ("--task[]", "--title", "--reason"), ()),
}

#: The commands (their words, `--home` aside) that `ds-rs ds` answers as Python does.
#: A word spelled `<name>` stands for any one word of the line (a projection's name); the others
#: must match exactly. `ds-rs ds --routes` spells the same list the same way.
ROUTED: frozenset[tuple[str, ...]] = frozenset(
    {
        ("spool", "ingest"),
        ("projection", "list"),
        ("projection", "status", "<name>"),
        *QUERY_SHAPES,
        *COMMAND_SHAPES,
        # Local reads that need neither a flag nor a positional (only `--home` is carried).
        *LOCAL_READS,
        *DOOR_COMMANDS,
    }
)

#: The commands (their first two words) that `ds-rs ds` answers with their own arguments; the
#: list `ds-rs ds --verb-routes` prints. Rust, not this module, reads the arguments.
ROUTED_WITH_ARGUMENTS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("work-order", "start"),
        ("work-order", "task-start"),
        ("work-order", "task-done"),
        ("work-order", "create"),
        ("work-order", "add-task"),
        ("work-order", "close"),
    }
)

#: Command prefixes whose remaining arguments `ds-rs ds` parses itself (exact argparse spellings
#: only; anything else it declines with 78 and Python answers). `ds-rs ds --prefix-routes` prints
#: the same list and a test fails when they differ.
ROUTED_ARGS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("config", "show"),
        ("config", "set"),
        ("diagnostics", "list"),
        ("diagnostics", "clear"),
        ("escalation", "list"),
        ("escalation", "status"),
        ("escalation", "resolve"),
        ("status",),
        ("restore-check",),
        ("restore",),
        ("backup",),
        ("files", "list"),
        ("files", "read"),
        ("files", "write"),
        ("files", "add"),
        ("repair",),
        ("update",),
    }
)

#: Set for the child of an argument route: where this interpreter's `core` package is (the code
#: root Python resolves packs, migrations and the default source root from).
CODE_ROOT_ENV = "DS_ROUTER_CODE_ROOT"
CODE_ROOT = Path(__file__).resolve().parents[2]
#: Also set: this interpreter, which a `work-order close` runs each TEST-CHECK under (as Python's
#: `verify_executor` does with `sys.executable`).
PYTHON_ENV = "DS_ROUTER_PYTHON"

#: What `ds-rs ds` exits with, printing nothing, when it does not answer an invocation.
NOT_ROUTED = 78
#: Exit codes that mean "Rust did not run this"; 2 is clap's usage error from a binary
#: built before the `ds` subcommand existed. A routed command exits 0 or 1.
FALLBACK_CODES = (NOT_ROUTED, 2)

BIN_ENV = "DS_RS_BIN"
FORCE_ENV = "DS_FORCE_PYTHON"
_BINARY = "ds-rs.exe" if os.name == "nt" else "ds-rs"


def _forced() -> bool:
    return os.environ.get(FORCE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _words(argv: list[str]) -> tuple[str | None, tuple[str, ...]] | None:
    """(`--home` value, the other words), or None when anything else is on the line."""
    home: str | None = None
    words: list[str] = []
    it = iter(argv)
    for arg in it:
        if arg == "--home" or arg.startswith("--home="):
            if home is not None:
                return None
            if arg == "--home":
                value = next(it, None)
                if value is None:
                    return None
            else:
                value = arg.split("=", 1)[1]
            home = value
        elif arg.startswith("-"):
            return None
        else:
            words.append(arg)
    return home, tuple(words)


def _argument_route(argv: list[str]) -> tuple[str | None, tuple[str, ...]] | None:
    """(`--home` value, the command's first two words) for a `ROUTED_WITH_ARGUMENTS` command.

    `--home` is read only where argparse reads it, before the command. Everything after the two
    words is left for `ds-rs ds` to judge.
    """
    rest = list(argv)
    home: str | None = None
    if rest and rest[0] == "--home" and len(rest) > 1:
        home, rest = rest[1], rest[2:]
    elif rest and rest[0].startswith("--home="):
        home, rest = rest[0].split("=", 1)[1], rest[1:]
    if len(rest) >= 2 and (rest[0], rest[1]) in ROUTED_WITH_ARGUMENTS:
        return home, (rest[0], rest[1])
    return None


def _prefix_command(argv: list[str]) -> tuple[str | None, tuple[str, ...]] | None:
    """(`--home` value, the `ROUTED_ARGS` entry the line starts with), or None.

    Only a `--home` in front of the command is carried: argparse takes global options there
    and nowhere else.
    """
    home: str | None = None
    rest = list(argv)
    if rest and rest[0] == "--home":
        if len(rest) < 2:
            return None
        home, rest = rest[1], rest[2:]
    elif rest and rest[0].startswith("--home="):
        home, rest = rest[0].split("=", 1)[1], rest[1:]
    for entry in sorted(ROUTED_ARGS, key=len, reverse=True):
        if tuple(rest[: len(entry)]) == entry:
            return home, entry
    return None


def pack_catalog_reason() -> str | None:
    """Why a pack catalog may be in play (so Rust cannot know the work-order types), or None.

    Python reads work-order types from a catalog's `packs.yaml`: the one `DREAM_STUDIO_CATALOG_ROOT`
    names, the `dream_catalog` package's, or one in the code root. Any of them can add types or
    fail to load, and every `work-order` command then answers for it.
    """
    if os.environ.get("DREAM_STUDIO_CATALOG_ROOT"):
        return "DREAM_STUDIO_CATALOG_ROOT is set"
    if (CODE_ROOT / "packs.yaml").exists():
        return f"{CODE_ROOT / 'packs.yaml'} exists"
    try:
        if importlib.util.find_spec("dream_catalog") is not None:
            return "the dream_catalog package is importable"
    except (ImportError, ValueError):
        return "the dream_catalog package could not be looked up"
    return None


def _shapes() -> dict[tuple[str, ...], tuple[int, tuple[str, ...], tuple[str, ...]]]:
    """Every shaped command: the read-only queries and the commands that change the authority."""
    return {**QUERY_SHAPES, **COMMAND_SHAPES}


def _query_words(argv: list[str]) -> tuple[str | None, tuple[str, ...]] | None:
    """(`--home` value, command words) when `argv` is exactly one QUERY_SHAPES or COMMAND_SHAPES line, else None."""
    home: str | None = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--home" or arg.startswith("--home="):
            if arg == "--home":
                value = argv[i + 1] if i + 1 < len(argv) else "-"
                i += 2
            else:
                value = arg.split("=", 1)[1]
                i += 1
            if home is not None or value.startswith("-"):
                return None
            home = value
        else:
            break
    rest = argv[i:]
    for path, (operands, with_value, without_value) in _shapes().items():
        if tuple(rest[: len(path)]) != path:
            continue
        seen: set[str] = set()
        count = 0
        tail = iter(rest[len(path) :])
        for arg in tail:
            if not arg.startswith("-"):
                count += 1
                continue
            flag, eq, inline = arg.partition("=") if arg.startswith("--") else (arg, "", "")
            # A value option listed as `--flag[]` may repeat (argparse `action="append"`).
            repeats = flag + "[]" in with_value
            takes_value = flag in with_value or repeats
            if not (takes_value or flag in without_value) or (flag in seen and not repeats):
                return None
            seen.add(flag)
            if takes_value:
                value = inline if eq else next(tail, "-")
                if value.startswith("-"):
                    return None
            elif eq:
                return None
        return (home, path) if count == operands else None
    return None


def is_routed(words: tuple[str, ...]) -> bool:
    """Is this line's words one entry of `ROUTED` (a `<placeholder>` entry matching any one word)?"""
    return any(
        len(entry) == len(words)
        and all(
            (want.startswith("<") and want.endswith(">")) or want == word
            for want, word in zip(entry, words)
        )
        for entry in ROUTED
    )


def _door_line(argv: list[str]) -> tuple[str, tuple[str, ...]] | None:
    """(`--home` value, (group, command)) for a line that starts with `--home DIR` and names a
    door command, whatever flags follow; None for any other line. The flags are Rust's to read."""
    if argv[:1] == ["--home"] and len(argv) >= 2:
        home, rest = argv[1], argv[2:]
    elif argv and argv[0].startswith("--home="):
        home, rest = argv[0].split("=", 1)[1], argv[1:]
    else:
        return None
    if len(rest) >= 2 and (rest[0], rest[1]) in DOOR_COMMANDS:
        return home, (rest[0], rest[1])
    return None


def find_binary(home: str | None) -> tuple[Path | None, str]:
    """The `ds-rs` binary and a sentence saying where it came from, or why there is none."""
    named = os.environ.get(BIN_ENV)
    if named:
        path = Path(named)
        if path.is_file():
            return path, f"{BIN_ENV}={named}"
        return None, f"{BIN_ENV} names {named}, which is not a file"
    directories: list[tuple[Path, str]] = []
    chosen_home = home or os.environ.get("DREAM_STUDIO_HOME")
    if chosen_home:
        directories.append((Path(chosen_home) / "bin", "the home's bin directory"))
    entry = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if entry is not None:
        directories.append((entry.resolve().parent, "next to the launcher"))
    directories.append((Path(sys.executable).resolve().parent, "next to the interpreter"))
    directories.append((Path(__file__).resolve().parents[2], "in the source root"))
    for directory, where in directories:
        candidate = directory / _BINARY
        if candidate.is_file():
            return candidate, f"{candidate} ({where})"
    return (
        None,
        f"no {_BINARY} found ({BIN_ENV} unset; looked in the home's bin, next to the launcher, the interpreter and the source root)",
    )


def resolve(argv: list[str]) -> dict[str, object]:
    """What `ds <argv>` would run, and why. Starts nothing."""
    with_arguments = _argument_route(argv)
    query = _query_words(argv)
    parsed = with_arguments or query or _words(argv)
    if query is None and with_arguments is None and (parsed is None or not is_routed(parsed[1])):
        # `--home DIR client show X`: X is an argument, not a word of the command.
        parsed = _door_line(argv) or parsed
    prefix = None
    if with_arguments is None and (parsed is None or not is_routed(parsed[1])):
        prefix = _prefix_command(argv)
    if prefix is not None:
        command = " ".join(prefix[1])
    else:
        command = " ".join(parsed[1]) if parsed else None
    report: dict[str, object] = {"command": command, "implementation": "python", "binary": None}
    if prefix is not None:
        if _forced():
            report["reason"] = f"{FORCE_ENV} is set"
        else:
            binary, why = find_binary(prefix[0])
            if binary is None:
                report["reason"] = why
            else:
                report.update(
                    implementation="rust",
                    binary=str(binary),
                    reason=(
                        f"routed command prefix; binary: {why}. ds-rs parses the arguments itself "
                        "and may still decline at run time (exit 78: only Python can answer)"
                    ),
                )
        return report
    if with_arguments is not None:
        catalog = pack_catalog_reason()
        if _forced():
            report["reason"] = f"{FORCE_ENV} is set"
        elif catalog:
            report["reason"] = f"a pack catalog may declare work-order types: {catalog}"
        else:
            binary, why = find_binary(parsed[0])
            if binary is None:
                report["reason"] = why
            else:
                report.update(
                    implementation="rust",
                    binary=str(binary),
                    reason=(
                        f"routed command with its own arguments; binary: {why}. ds-rs reads the "
                        "arguments and may still decline at run time (exit 78) for any spelling or "
                        "situation it does not answer exactly; Python then runs it"
                    ),
                )
        return report
    if parsed is None:
        report["reason"] = "the line has a flag the router does not carry to Rust (only --home is)"
    elif not is_routed(parsed[1]) or (query is None and parsed[1] in _shapes()):
        # A shaped command is routed only in a spelling `_query_words` took: `_words` drops
        # `--home` wherever it stands, which for one of these is a line Python rejects (exit 2).
        report["reason"] = "not on the routed list (ROUTED in interfaces/cli/ds_route.py)"
    elif _forced():
        report["reason"] = f"{FORCE_ENV} is set"
    else:
        binary, why = find_binary(parsed[0])
        if binary is None:
            report["reason"] = why
        else:
            report.update(
                implementation="rust",
                binary=str(binary),
                reason=(
                    f"routed command; binary: {why}. ds-rs may still decline at run time "
                    "(exit 78: only Python can answer) and Python then runs it"
                ),
            )
    return report


def route(argv: list[str]) -> int | None:
    """Run `ds <argv>` in Rust and return its exit code, or None for Python to run it.

    Also answers `--which-impl`. Nothing is printed or written unless the command ran.
    """
    if argv and argv[0] == "--which-impl":
        print(json.dumps(resolve(argv[1:]), indent=2))
        return 0
    report = resolve(argv)
    if report["implementation"] != "rust":
        return None
    child_env = None
    if _argument_route(argv) is not None:
        child_env = {**os.environ, CODE_ROOT_ENV: str(CODE_ROOT), PYTHON_ENV: sys.executable}
    try:
        done = subprocess.run([str(report["binary"]), "ds", *argv], check=False, env=child_env)
    except OSError:
        return None  # not executable here (wrong platform, no permission): Python answers
    if done.returncode in FALLBACK_CODES:
        return None
    # A negative code is a signal on POSIX; a shell reports it as 128 + the signal.
    return done.returncode if done.returncode >= 0 else 128 - done.returncode


def main(argv: list[str] | None = None) -> int:
    """The console-script entry: route, else import the Python command tree and run it."""
    args = sys.argv[1:] if argv is None else argv
    routed = route(args)
    if routed is not None:
        return routed
    from interfaces.cli.ds import main as python_main

    return python_main(args)
