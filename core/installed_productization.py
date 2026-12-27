"""Runtime backup and restore for Dream Studio's local state (``studio.db``).

``ds backup``, ``ds restore-check`` and ``ds restore`` protect the SQLite authority.
Every other installed-platform flow (first-run setup, adapter repair, legacy
migration, uninstall, acceptance) is gone: Dream Studio is a harness, not an
installer.
"""

from __future__ import annotations

from .installed_productization_backup import (
    backup_runtime,
    restore_runtime,
    restore_runtime_check,
)

__all__ = [
    "backup_runtime",
    "restore_runtime",
    "restore_runtime_check",
]
