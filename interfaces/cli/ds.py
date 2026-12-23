"""Global Dream Studio command surface.

This CLI is designed to run from outside the repository. It resolves Dream
Studio source/state through explicit arguments or installed runtime config,
never by assuming the caller's current working directory is the repo.

This module is a thin hub/dispatcher. All implementation logic lives in
``interfaces.cli.commands.<group>`` modules.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import contextlib
import os
import sys
from pathlib import Path

if not __package__:
    # Run as a script (`py interfaces/cli/ds.py`) from a checkout: make its packages
    # importable. Imported as a package -- the installed console script, `-m` -- this
    # never runs, so an installed app never puts a checkout on sys.path.
    _script_root = str(Path(__file__).resolve().parents[2])
    if _script_root not in sys.path:
        sys.path.insert(0, _script_root)

from core.config.paths import code_root  # noqa: E402

#: The code root: the checkout, or the installed app (core.config.paths.code_root).
REPO_ROOT = code_root()

# Core imports used in main(). installed_runtime_model is re-exported here (not
# called in this module) because core.health.status and test patches resolve it
# via interfaces.cli.ds.installed_runtime_model — the single patch-point convention.
from core.installed_runtime import resolve_installed_runtime_paths  # noqa: E402
from core.installed_runtime import installed_runtime_model  # noqa: E402,F401
from core.work_orders.type_registry import PackManifestError  # noqa: E402

# Per-group command modules
from interfaces.cli.commands import analyze  # noqa: E402
from interfaces.cli.commands import ci as ci_cmd  # noqa: E402
from interfaces.cli.commands import client as client_cmd  # noqa: E402
from interfaces.cli.commands import config  # noqa: E402
from interfaces.cli.commands import design_brief  # noqa: E402
from interfaces.cli.commands import diagnostics  # noqa: E402
from interfaces.cli.commands import eval as eval_cmd  # noqa: E402
from interfaces.cli.commands import integrate  # noqa: E402
from interfaces.cli.commands import mcp as mcp_cmd  # noqa: E402
from interfaces.cli.commands import verified_run as verified_run_cmd  # noqa: E402
from interfaces.cli.commands import milestone  # noqa: E402
from interfaces.cli.commands import prd  # noqa: E402
from interfaces.cli.commands import pulse as pulse_cmd  # noqa: E402
from interfaces.cli.commands import profile as profile_cmd  # noqa: E402
from interfaces.cli.commands import project  # noqa: E402
from interfaces.cli.commands import grader  # noqa: E402
from interfaces.cli.commands import prove as prove_cmd  # noqa: E402
from interfaces.cli.commands import enforce as enforce_cmd  # noqa: E402
from interfaces.cli.commands import review as review_cmd  # noqa: E402
from interfaces.cli.commands import self_install as self_install_cmd  # noqa: E402
from interfaces.cli.commands import skill  # noqa: E402
from interfaces.cli.commands import system  # noqa: E402
from interfaces.cli.commands import task  # noqa: E402
from interfaces.cli.commands import work_order  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]


def build_parser() -> argparse.ArgumentParser:
    """The whole `ds` command tree, without parsing anything.

    Separated from main() so the tree can be inspected in-process: `ds work-order
    create --help` raised TypeError from an unescaped % in a help string, and the only
    way to prove every other subcommand's help renders was to shell out to each one.
    tests/unit/test_every_help_renders.py walks this instead.
    """
    parser = argparse.ArgumentParser(prog="ds", description="Dream Studio global command")
    parser.add_argument("--source-root", default=None, help="Dream Studio source/build root")
    parser.add_argument("--home", default=None, help="Dream Studio user-local state root")
    parser.add_argument(
        "--debug", action="store_true", help="Emit diagnostic output (DB path, authority, command)"
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    # -----------------------------------------------------------------------
    # Flat / system-level commands (registered via commands/system.py)
    # -----------------------------------------------------------------------
    system.register(subcommands)

    # -----------------------------------------------------------------------
    # Delegated command groups (registered via their legacy add_*_subcommand modules)
    # -----------------------------------------------------------------------
    # spool subcommand group (Slice 3)
    from interfaces.cli.ds_spool import add_spool_subcommand

    add_spool_subcommand(subcommands)

    # workflow subcommand group (Slice 9b)
    from interfaces.cli.ds_workflow import add_workflow_subcommand

    add_workflow_subcommand(subcommands)

    # learn subcommand group (Phase 19.3)
    from interfaces.cli.ds_learn import add_learn_subcommand

    add_learn_subcommand(subcommands)

    # memory subcommand group (Slice 5d)
    from interfaces.cli.ds_memory import add_memory_subcommand

    add_memory_subcommand(subcommands)

    # files subcommand group (WO-TS5)
    from interfaces.cli.ds_files import add_files_subcommand

    add_files_subcommand(subcommands)

    from interfaces.cli.ds_usage import add_usage_subcommand

    add_usage_subcommand(subcommands)

    from interfaces.cli.ds_gate import add_gate_subcommand

    add_gate_subcommand(subcommands)

    # escalation subcommand group (WO-FILESDB-C4B S2)
    from interfaces.cli.ds_escalation import add_escalation_subcommand

    add_escalation_subcommand(subcommands)

    # render subcommand group — findings normalised across every producer
    from interfaces.cli.ds_render import add_render_subcommand

    add_render_subcommand(subcommands)

    # projection subcommand group (Phase 18.1.5)
    from interfaces.cli.projection_cli import add_projection_subcommand

    add_projection_subcommand(subcommands)

    # Per-group command modules (commands/ package)
    project.register(subcommands)
    profile_cmd.register(subcommands)
    client_cmd.register(subcommands)
    integrate.register(subcommands)
    skill.register(subcommands)
    work_order.register(subcommands)
    design_brief.register(subcommands)
    milestone.register(subcommands)
    pulse_cmd.register(subcommands)
    prd.register(subcommands)
    task.register(subcommands)
    grader.register(subcommands)
    prove_cmd.register(subcommands)
    enforce_cmd.register(subcommands)
    review_cmd.register(subcommands)
    ci_cmd.register(subcommands)
    analyze.register(subcommands)
    eval_cmd.register(subcommands)
    config.register(subcommands)
    diagnostics.register(subcommands)
    mcp_cmd.register(subcommands)
    verified_run_cmd.register(subcommands)
    self_install_cmd.register(subcommands)

    # -----------------------------------------------------------------------
    # Parse & resolve globals
    # -----------------------------------------------------------------------
    return parser


def home_variables(home: Path) -> dict[str, str]:
    """Every environment name for a location --home decides, and its value under `home`.

    EVERY NAME FOR THE HOME, not the one most code reads. `DS_DREAM_STUDIO_HOME` is an
    alternate spelling integrations/manifest.py and `ds render` read first, and `DS_HOME`
    one the event-enqueue hook reads; with only DREAM_STUDIO_HOME set, `ds --home X render
    findings` read and wrote under an inherited DS_DREAM_STUDIO_HOME and nothing landed in
    X (boundary-semantics lane, round 2). tests/unit/test_home_means_home.py fails when
    production code reads a *_HOME name this does not set.
    """
    return {
        "DREAM_STUDIO_HOME": str(home),
        "DS_DREAM_STUDIO_HOME": str(home),
        "DS_HOME": str(home),
        "DS_SPOOL_ROOT": str(home / "events"),
        "DREAM_STUDIO_DB_PATH": str(home / "state" / "studio.db"),
    }


@contextlib.contextmanager
def _home_environment(home: Path | None):
    """--HOME MEANS HOME FOR EVERYTHING THIS COMMAND WRITES.

    The argument reached the functions that take a dream_studio_home, and not the event
    path or the projection runner, which resolve their locations from process
    environment: a `--home <scratch> work-order create` wrote its event to the default
    spool, created a default studio.db, and left the --home authority empty (measured
    2026-09-23). So the variables those paths read are set from --home.

    The flag wins over an inherited variable. The first version filled in only unset
    ones, and the runtime-check image sets DREAM_STUDIO_HOME itself: there, `--home` never
    took effect and analytics landed in the image's home (found by the boundary-semantics
    lane, 2026-09-23). The previous values come back when the command returns, so an
    in-process caller does not inherit the export.
    """
    if home is None:
        yield
        return
    wanted = home_variables(home)
    previous = {key: os.environ.get(key) for key in wanted}
    os.environ.update(wanted)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


#: Commands whose answer comes from the authority; they refuse in a home that lost it.
_AUTHORITY_COMMANDS = frozenset(
    {
        "client",
        "design-brief",
        "escalation",
        "learn",
        "memory",
        "migrate",
        "milestone",
        "prd",
        "profile",
        "project",
        "pulse",
        "review",
        "status",
        "task",
        "validate",
        "work-order",
    }
)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # --source-root, then DREAM_STUDIO_SOURCE_ROOT (which core.installed_runtime documents
    # and this used to ignore), then the code root this `ds` is running from.
    _source = args.source_root or os.environ.get("DREAM_STUDIO_SOURCE_ROOT")
    source_root = Path(_source).resolve() if _source else REPO_ROOT
    home = Path(args.home).resolve() if args.home else None
    with _home_environment(home):
        return _run(parser, args, source_root, home)


def _run(parser, args, source_root: Path, home: Path | None) -> int:

    if getattr(args, "debug", False):
        try:
            _paths = resolve_installed_runtime_paths(
                source_root=source_root, dream_studio_home=home
            )
            _db_path = _paths.sqlite_path
        except Exception as _e:
            _db_path = f"<error: {_e}>"
        print(f"[debug] source_root: {source_root}", file=sys.stderr)
        print(f"[debug] dream_studio_home: {home}", file=sys.stderr)
        print(f"[debug] db_path: {_db_path}", file=sys.stderr)
        print(f"[debug] command: {getattr(args, 'command', None)}", file=sys.stderr)
        _sub = (
            getattr(args, "work_order_command", None)
            or getattr(args, "project_command", None)
            or getattr(args, "client_command", None)
        )
        if _sub:
            print(f"[debug] subcommand: {_sub}", file=sys.stderr)

    # -----------------------------------------------------------------------
    # Dispatch
    # -----------------------------------------------------------------------
    # A command that reads or writes the authority refuses, loudly and with the way back,
    # in a home that has had an install and lost it: these used to answer "No open
    # escalations.", HEALTHY, or ready:false with exit 0, over an authority that was gone.
    # A whole command in _AUTHORITY_COMMANDS, or one subcommand that declares it reads the
    # authority with set_defaults(reads_authority=True).
    if args.command in _AUTHORITY_COMMANDS or getattr(args, "reads_authority", False):
        from core.config.database import _default_db_path
        from core.config.sqlite_bootstrap import lost_authority_message

        lost = lost_authority_message(_default_db_path())
        if lost:
            print(json.dumps({"ok": False, "error": lost}, indent=2), file=sys.stderr)
            return 1
    try:
        # System-level flat commands
        if args.command in system.SYSTEM_COMMANDS:
            return system.dispatch(args, source_root=source_root, dream_studio_home=home)

        # Commands delegated to the legacy add_*_subcommand modules
        if args.command == "memory":
            if hasattr(args, "func"):
                return args.func(args)
            print("Usage: ds memory <subcommand>", file=sys.stderr)
            return 1
        if args.command == "spool":
            if hasattr(args, "func"):
                return args.func(args)
            print("Usage: ds spool <subcommand>", file=sys.stderr)
            return 1
        if args.command == "workflow":
            if hasattr(args, "func"):
                return args.func(args)
            print("Usage: ds workflow <subcommand>", file=sys.stderr)
            return 1
        if args.command == "learn":
            if hasattr(args, "func"):
                return args.func(args)
            print("Usage: ds learn review [--limit N] [--batch]", file=sys.stderr)
            return 1
        if args.command == "render":
            if hasattr(args, "func"):
                return args.func(args)
            print("Usage: ds render findings [--open] [--json]", file=sys.stderr)
            return 1
        if args.command == "files":
            if hasattr(args, "func"):
                return args.func(args)
            print("Usage: ds files <subcommand>", file=sys.stderr)
            return 1
        if args.command == "usage":
            if hasattr(args, "func"):
                return args.func(args)
            print("Usage: ds usage record", file=sys.stderr)
            return 1
        if args.command == "gate":
            if hasattr(args, "func"):
                return args.func(args)
            print("Usage: ds gate record", file=sys.stderr)
            return 1
        if args.command == "escalation":
            if hasattr(args, "func"):
                return args.func(args)
            print("Usage: ds escalation <subcommand>", file=sys.stderr)
            return 1
        if args.command == "projection":
            from interfaces.cli.projection_cli import handle_projection_command

            return handle_projection_command(args)

        # Commands delegated to commands/ package modules
        if args.command == "project":
            return project.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "profile":
            return profile_cmd.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "client":
            return client_cmd.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "integrate":
            return integrate.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "skill":
            return skill.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "work-order":
            return work_order.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "design-brief":
            return design_brief.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "milestone":
            return milestone.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "prd":
            return prd.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "task":
            return task.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "pulse":
            return pulse_cmd.handle(args)
        if args.command == "diagnostics":
            return diagnostics.dispatch(args)
        if args.command == "config":
            return config.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "mcp":
            return mcp_cmd.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "verified-run":
            return verified_run_cmd.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "self-install":
            return self_install_cmd.dispatch(args, dream_studio_home=home)
        if args.command == "grader":
            return grader.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "prove":
            return prove_cmd.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "enforce":
            return enforce_cmd.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "review":
            return review_cmd.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "ci":
            return ci_cmd.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "analyze":
            return analyze.dispatch(args, source_root=source_root, dream_studio_home=home)
        if args.command == "eval":
            return eval_cmd.dispatch(args, source_root=source_root)

    except PackManifestError as exc:
        # ONE line, naming the file and the pack, and where to look: the registry is read by
        # every command that touches a work-order type, so this is what an operator sees first.
        print(f"error: {exc} (run `ds doctor` for the manifest check)", file=sys.stderr)
        return 1
    except (RuntimeError, sqlite3.Error, ValueError) as exc:
        message = str(exc)
        if isinstance(exc, sqlite3.DatabaseError) and (
            "not a database" in message or "malformed" in message
        ):
            # A corrupt authority: say which file and how to restore it, not just
            # "file is not a database".
            from core.config.database import _default_db_path
            from core.config.sqlite_bootstrap import unreadable_authority_message

            message = unreadable_authority_message(_default_db_path(), exc)
        print(json.dumps({"ok": False, "error": message}, indent=2), file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
