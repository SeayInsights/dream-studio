"""ds system command group — backup/restore of the local state (studio.db).

Split from interfaces/cli/commands/system.py (WO-GF-CLI-split). The facade at
interfaces/cli/commands/system.py re-exports this module's public+private
surface; interfaces/cli/commands/system_dispatch.py composes register_lifecycle()/
dispatch_lifecycle() together with the other three group siblings.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from interfaces.cli.cli_utils import _print, _require_home_for_install

# ---------------------------------------------------------------------------
# Parser registration
# ---------------------------------------------------------------------------

#: Commands handled by this group.
LIFECYCLE_COMMANDS = frozenset(
    {
        "backup",
        "restore-check",
        "restore",
    }
)


def register_lifecycle(subcommands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Attach the backup/restore-check/restore subparsers."""

    backup = subcommands.add_parser("backup", help="Plan or create a runtime backup")
    backup.add_argument("--backup-dir", default=None)
    backup.add_argument("--execute", action="store_true", default=False)

    restore = subcommands.add_parser("restore-check", help="Validate a backup without restoring it")
    restore.add_argument("--backup-path", required=True)

    restore_cmd = subcommands.add_parser(
        "restore",
        help=(
            "Restore state from a backup. Default is a dry-run; --execute applies, "
            "taking a pre-restore backup of current state first. --force overrides "
            "a not-restore-ready backup."
        ),
    )
    restore_cmd.add_argument("backup_path", help="Path to the backup directory to restore from")
    restore_cmd.add_argument("--execute", action="store_true", default=False)
    restore_cmd.add_argument("--force", action="store_true", default=False)
    restore_cmd.add_argument("--backup-dir", default=None, dest="backup_dir")


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def dispatch_lifecycle(
    args: argparse.Namespace,
    *,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Route a backup/restore-check/restore command."""
    from core.installed_productization import (
        backup_runtime,
        restore_runtime,
        restore_runtime_check,
    )

    if args.command == "backup":
        return _print(
            backup_runtime(
                source_root=source_root,
                dream_studio_home=dream_studio_home or _require_home_for_install(args.command),
                backup_dir=args.backup_dir,
                execute=args.execute,
            )
        )

    if args.command == "restore-check":
        return _print(
            restore_runtime_check(
                source_root=source_root,
                dream_studio_home=dream_studio_home or _require_home_for_install(args.command),
                backup_path=args.backup_path,
            )
        )

    if args.command == "restore":
        return _print(
            restore_runtime(
                source_root=source_root,
                dream_studio_home=dream_studio_home or _require_home_for_install(args.command),
                backup_path=args.backup_path,
                backup_dir=args.backup_dir,
                execute=bool(args.execute),
                force=bool(args.force),
            )
        )

    return 1
