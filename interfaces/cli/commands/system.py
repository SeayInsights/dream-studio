"""ds system-level command group — flat/system commands.

Handles the flat commands that do not belong to a named entity group: status,
version, doctor, repair, update, validate, migrate, analytics-ingest,
context-packet, backup, restore and restore-check.

WO-GF-CLI-split: this module is a thin facade over three content siblings —
``system_health`` (status/doctor/validate/migrate/...), ``system_analytics``
(analytics-ingest/context-packet) and ``system_lifecycle`` (backup/restore) —
composed by ``system_dispatch``. The names that used to live here are re-exported
below so existing imports and test patches
(``interfaces.cli.commands.system.<name>``) keep working unchanged.
"""

from __future__ import annotations

from interfaces.cli.commands.system_analytics import (
    ANALYTICS_COMMANDS,
    _analytics_ingest,
    dispatch_analytics,
    register_analytics,
)
from interfaces.cli.commands.system_dispatch import SYSTEM_COMMANDS, dispatch, register
from interfaces.cli.commands.system_health import (
    HEALTH_COMMANDS,
    _check_dispatcher_hooks,
    _check_failed_events,
    _check_version_current,
    _doctor_status,
    _migrate_command,
    _repair_plan,
    _update_command,
    _validate_status,
    _version_status,
    dispatch_health,
    register_health,
)
from interfaces.cli.commands.system_lifecycle import (
    LIFECYCLE_COMMANDS,
    dispatch_lifecycle,
    register_lifecycle,
)

__all__ = [
    # Composed facade surface
    "SYSTEM_COMMANDS",
    "register",
    "dispatch",
    # Group command sets
    "HEALTH_COMMANDS",
    "ANALYTICS_COMMANDS",
    "LIFECYCLE_COMMANDS",
    # Group register/dispatch functions
    "register_health",
    "dispatch_health",
    "register_analytics",
    "dispatch_analytics",
    "register_lifecycle",
    "dispatch_lifecycle",
    # system_health private helpers
    "_version_status",
    "_check_dispatcher_hooks",
    "_check_failed_events",
    "_check_version_current",
    "_doctor_status",
    "_update_command",
    "_repair_plan",
    "_validate_status",
    "_migrate_command",
    # system_analytics private helpers
    "_analytics_ingest",
]
