"""ds system command group — health/status/doctor/validate/migrate subcommands.

Split from interfaces/cli/commands/system.py (WO-GF-CLI-split). The facade at
interfaces/cli/commands/system.py re-exports this module's public+private
surface; interfaces/cli/commands/system_dispatch.py composes register_health()/
dispatch_health() together with the other three group siblings.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from interfaces.cli.cli_utils import _print

# ---------------------------------------------------------------------------
# Parser registration
# ---------------------------------------------------------------------------

#: Commands handled by this group.
HEALTH_COMMANDS = frozenset(
    {
        "status",
        "version",
        "doctor",
        "repair",
        "update",
        "validate",
        "migrate",
    }
)


def register_health(subcommands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Attach health/status/doctor/validate/migrate subparsers to *subcommands*."""

    subcommands.add_parser("status", help="Show installed runtime status")
    subcommands.add_parser("version", help="Show Dream Studio source/runtime version")

    _doctor_cmd = subcommands.add_parser(
        "doctor",
        help="Verify Studio authority and the installed runtime",
        description=(
            "Verify Studio authority and installed runtime health, including whether\n"
            "retired Studio provider hooks remain. Use this after `ds self-install`.\n"
            "For DB-level health (schema version, migrations), use `ds validate`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _doctor_cmd.add_argument("--fix", action="store_true", help="Attempt to fix failing checks")
    _doctor_cmd.add_argument(
        "--record-counts",
        action="store_true",
        help=(
            "Record the authority's business row counts as the baseline later runs warn "
            "against (the one write a doctor run makes, and only with this flag). Refused "
            "when the counts dropped since the last baseline, unless --accept-drop"
        ),
    )
    _doctor_cmd.add_argument(
        "--accept-drop",
        action="store_true",
        help="With --record-counts: record counts that are lower than the last baseline",
    )

    subcommands.add_parser("repair", help="Plan repair actions without mutating state")

    _update_cmd = subcommands.add_parser("update", help="Update Dream Studio integration pack")
    _update_cmd.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Show what would change without installing",
    )

    subcommands.add_parser(
        "validate",
        help="Verify DB health (schema version, migrations)",
        description=(
            "Verify DB health: schema version and migration completeness. Use this after\n"
            "migrations or DB-related changes. For installed runtime health, use\n"
            "`ds doctor`."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    migrate_cmd = subcommands.add_parser(
        "migrate", help="Manage migration activation state on the live authority DB"
    )
    migrate_sub = migrate_cmd.add_subparsers(dest="migrate_subcommand", required=True)
    migrate_sub.add_parser("status", help="Show merged-but-not-activated migrations")
    migrate_sub.add_parser(
        "init",
        help=(
            "Create a new, empty authority at the released schema. In a home that has had "
            "an install, only when DREAM_STUDIO_CREATE_AUTHORITY names its path."
        ),
    )
    migrate_activate_cmd = migrate_sub.add_parser(
        "activate",
        help="Apply pending-activation migrations (operator-invoked; creates backup first)",
    )
    migrate_activate_cmd.add_argument(
        "--db-path",
        default=None,
        dest="db_path",
        help="Override live DB path (default: ~/.dream-studio/state/studio.db)",
    )
    migrate_activate_cmd.add_argument(
        "--confirm",
        action="store_true",
        default=False,
        help="Skip interactive confirmation prompt and apply immediately",
    )


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def dispatch_health(
    args: argparse.Namespace,
    *,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Route a health/status/doctor/validate/migrate command to its implementation."""
    if args.command == "status":
        from core.health.status import get_runtime_status

        return _print(
            get_runtime_status(source_root=source_root, dream_studio_home=dream_studio_home)
        )

    if args.command == "version":
        return _print(_version_status(source_root=source_root, dream_studio_home=dream_studio_home))

    if args.command == "doctor":
        report = _doctor_status(
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            fix=getattr(args, "fix", False),
            record_counts=getattr(args, "record_counts", False),
            accept_drop=getattr(args, "accept_drop", False),
        )
        _print(report)
        # Exit 1 when business data may be at risk (core.health.authority_data warnings,
        # an installed-app mismatch, or a refused --record-counts); other findings keep
        # the status field as their signal.
        return 1 if report.get("authority_attention") else 0

    if args.command == "update":
        return _update_command(
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            dry_run=getattr(args, "dry_run", False),
        )

    if args.command == "repair":
        return _print(_repair_plan(source_root=source_root, dream_studio_home=dream_studio_home))

    if args.command == "validate":
        return _print(
            _validate_status(source_root=source_root, dream_studio_home=dream_studio_home)
        )

    if args.command == "migrate":
        return _migrate_command(args)

    return 1


# ---------------------------------------------------------------------------
# Implementation helpers
# ---------------------------------------------------------------------------


def _version_status(*, source_root: Path, dream_studio_home: Path | None) -> dict[str, Any]:
    from core.health.version import get_version

    return get_version(source_root=source_root, dream_studio_home=dream_studio_home)


# One copy of each doctor check: these live in core.health.doctor_checks and are
# re-exported here for the names callers and tests already import from this module.
from core.health.doctor_checks import (  # noqa: E402, F401
    _check_dispatcher_hooks,
    _check_failed_events,
    _check_version_current,
)


def _doctor_status(
    *,
    source_root: Path,
    dream_studio_home: Path | None,
    fix: bool = False,
    record_counts: bool = False,
    accept_drop: bool = False,
) -> dict[str, Any]:
    from core.health.doctor import run_doctor_checks

    if fix:
        # Refreshing the platform profile is a write; a plain `ds doctor` is read-only.
        from core.config.platform import ensure_platform_recorded

        ensure_platform_recorded()
    return run_doctor_checks(
        source_root=source_root,
        dream_studio_home=dream_studio_home,
        fix=fix,
        record_counts=record_counts,
        accept_drop=accept_drop,
    )


def _update_command(
    *, source_root: Path, dream_studio_home: Path | None, dry_run: bool = False
) -> int:
    """Implement ``ds update [--dry-run]``.

    Stamps the installed-version marker when the source checkout's VERSION differs from it.
    Nothing is copied or installed: the app itself is built and switched by ``ds self-install``.
    """
    from interfaces.cli.ds import resolve_installed_runtime_paths

    paths = resolve_installed_runtime_paths(
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    repo_file = source_root / "VERSION"
    installed_file = paths.dream_studio_home / "state" / "installed-version"

    repo_version = repo_file.read_text(encoding="utf-8").strip() if repo_file.is_file() else None
    if repo_version is None:
        _print({"ok": False, "error": "VERSION file not found in source root"})
        return 1

    from core.config.paths import installed_version as _installed_version

    installed_version = _installed_version(paths.dream_studio_home)[0]

    drifted: list[str] = []
    if installed_version == repo_version:
        _print({"ok": True, "status": "already_current", "version": repo_version})
        return 0

    if dry_run:
        # Report WHY. Reaching here with drifted set means the versions are equal, and
        # "from 155 to 155" describes nothing an operator can act on -- the reinstall is
        # driven by changed source, not by a version bump.
        report = {
            "ok": True,
            "status": "update_available",
            "from": installed_version,
            "to": repo_version,
            "dry_run": True,
            "would_run": "write the installed-version marker",
        }
        if drifted:
            report["reason"] = "canonical source drifted from the installed manifest"
            report["drifted_file_count"] = len(drifted)
            report["drifted_sample"] = drifted[:5]
        _print(report)
        return 0

    from core.config.paths import is_source_checkout

    # Run from an installed app, the marker ("<version> <sha>") belongs to `ds self-install`.
    if is_source_checkout():
        installed_file.parent.mkdir(parents=True, exist_ok=True)
        installed_file.write_text(repo_version + "\n", encoding="utf-8")

    _print(
        {
            "ok": True,
            "status": "updated",
            "from": installed_version,
            "to": repo_version,
        }
    )
    return 0


def _repair_plan(*, source_root: Path, dream_studio_home: Path | None) -> dict[str, Any]:
    doctor = _doctor_status(source_root=source_root, dream_studio_home=dream_studio_home)
    actions = []
    if not doctor["checks"]["sqlite_exists"]:
        actions.append("Run ds migrate init to create the authority.")
    return {
        "model_name": "dream_studio_repair_plan",
        "derived_view": True,
        "primary_authority": False,
        "repair_executed": False,
        "mutation_authorized": False,
        "delete_authorized": False,
        "actions": actions,
        "status": "pass" if not actions else "attention_required",
        "rollback_guidance": "No rollback required; this command is plan-only.",
    }


def _validate_status(*, source_root: Path, dream_studio_home: Path | None) -> dict[str, Any]:
    from core.health.validate import run_validation

    return run_validation(source_root=source_root, dream_studio_home=dream_studio_home)


def _migrate_command(args: argparse.Namespace) -> int:
    from core.config.sqlite_bootstrap import activate_pending_migrations, pending_migrations_info

    # Activation state belongs to an authority, so "pending" is asked of the one this
    # command acts on: --db-path when given, else the default authority.
    db_path = Path(args.db_path).resolve() if getattr(args, "db_path", None) else None

    if args.migrate_subcommand == "status":
        pending = pending_migrations_info(db_path)
        if not pending:
            return _print(
                {"ok": True, "pending_count": 0, "message": "All merged migrations are activated."}
            )
        return _print(
            {
                "ok": True,
                "pending_count": len(pending),
                "message": (
                    f"{len(pending)} merged migration(s) await activation on the live authority."
                    " Run `ds migrate activate --confirm` to apply."
                ),
                "pending_migrations": pending,
            }
        )

    if args.migrate_subcommand == "init":
        # The deliberate way to start over. bootstrap_database's guard decides: a home that
        # never had an authority creates one, a home that had an install only with
        # DREAM_STUDIO_CREATE_AUTHORITY naming this file. Released migrations only.
        from core.config.database import _default_db_path
        from core.config.paths import home_dir
        from core.config.sqlite_bootstrap import (
            CREATE_AUTHORITY_ENV,
            bootstrap_database,
            has_authority_schema,
            is_unreadable_database,
            move_aside_first,
        )

        target = db_path or _default_db_path()
        if target.is_file() and is_unreadable_database(target):
            _print(
                {
                    "ok": False,
                    "error": (
                        f"{target} is not a readable SQLite database, and `migrate init` "
                        "creates an authority only where there is none: "
                        f"{move_aside_first(target)}, then run `migrate init` again."
                    ),
                }
            )
            return 1
        if target.is_file() and has_authority_schema(target):
            _print(
                {"ok": False, "error": f"{target} already holds an authority; nothing to create."}
            )
            return 1
        target.parent.mkdir(parents=True, exist_ok=True)
        version = bootstrap_database(target)
        home = home_dir()
        return _print(
            {
                "ok": True,
                "created": str(target),
                "schema_version": version,
                "next": (
                    f"unset {CREATE_AUTHORITY_ENV} now, so nothing else creates an authority "
                    f"by mistake, and record this authority's counts as the baseline with "
                    f"`ds --home {home} doctor --record-counts`."
                ),
            }
        )

    if args.migrate_subcommand == "activate":
        pending = pending_migrations_info(db_path)
        if not pending:
            return _print(
                {"ok": True, "applied": [], "message": "No pending migrations to activate."}
            )

        if not getattr(args, "confirm", False):
            print(f"\n  {len(pending)} migration(s) will be applied to the live authority DB:\n")
            for m in pending:
                print(f"    [{m['version']}] {m['description']}")
            print("\n  A backup will be created before applying.")
            print("  Re-run with --confirm to proceed.\n")
            return 0

        result = activate_pending_migrations(db_path)
        return _print(result)

    return 1
