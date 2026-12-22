"""Where every Claude hook and marketplace function goes when Studio runs a task itself.

This module is data plus two questions about it. It decides nothing at runtime: a
Studio-managed run never reads it, and never reads a hook either (the guard in
tests/unit/test_verified_run_migration_map.py parses core/verified_runs and fails if
an admission module imports or names a hook script).

A hook is one of three things.

* ``enforcement`` -- it can deny a tool call or block a stop. Inside a managed run the
  replacement is a Studio mechanism, named by ``replacement`` and proved by the test
  nodes in ``proof``. A hook is only removable when the replacement covers the hook's
  whole duty (``covers_whole_duty``). Today none does, so none is removable, and the
  guard fails if one is dropped from either hook configuration.
* ``telemetry`` -- it records what happened. It may stay, optional, and no managed
  run's verdict, admission or retry decision may depend on it.
* ``advisory`` -- it adds context or a reminder to an interactive session. It has no
  harness counterpart and needs none.

``MARKETPLACE`` records where the former Studio marketplace components went.
The optional catalog owns agents and skills; Studio retains interactive hook
installation while managed runs use their own evidence and admission path.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Role = Literal["enforcement", "telemetry", "advisory"]


@dataclass(frozen=True)
class HookEntry:
    role: Role
    note: str
    #: ``module:symbol`` of the Studio mechanism that does this hook's job in a managed run.
    replacement: str | None = None
    #: pytest node ids (``path::test``) that show the replacement doing it.
    proof: tuple[str, ...] = ()
    #: True only if the replacement does everything the hook does, in every session it runs in.
    covers_whole_duty: bool = False


_PROV = "tests/unit/test_verified_run_providers.py::"

HOOKS: dict[str, HookEntry] = {
    "runtime/hooks/meta/on-edit-enforce.py": HookEntry(
        "enforcement",
        "Its one deny is writing planning state to .planning/** on disk (zero_disk_planning). "
        "The work-order requirement it also checks is observe-only in the code. A managed run "
        "confines every write to its own clone with WorkspacePolicy, which is a different "
        "boundary: it does not know the .planning convention, so that rule is not replaced.",
        "core.verified_runs.providers.base:WorkspacePolicy",
        (
            _PROV
            + "test_mediated_default_policy_refuses_an_absolute_path_outside_and_a_sibling_with_the_same_prefix",
            _PROV + "test_mediated_default_policy_refuses_a_link_that_leaves_the_workspace",
            _PROV + "test_approval_relay_no_event_is_decided_by_a_hook",
        ),
    ),
    "runtime/hooks/meta/on-stop-enforce.py": HookEntry(
        "telemetry",
        "Records session-end authority writes. Its docstring still says it blocks a stop; the "
        "code only records the would-be block and allows the stop. A managed run decides "
        "whether a completion claim is supported from recorded checks and the captured tree "
        "(core.verified_runs.verdict:decide), not from this.",
    ),
    "runtime/hooks/meta/on-edit-dispatch.py": HookEntry(
        "telemetry",
        "PostToolUse dispatcher for edit observers (correction log, game validation, "
        "security pattern scan, structure nudge). Observes after the edit.",
    ),
    "runtime/hooks/meta/on-prompt-dispatch.py": HookEntry(
        "advisory", "UserPromptSubmit dispatcher for context injection, routing and reminders."
    ),
    "runtime/hooks/meta/on-stop-dispatch.py": HookEntry(
        "telemetry", "Stop dispatcher for session-end recording and reminders."
    ),
    "runtime/hooks/apps/on-game-validate.py": HookEntry(
        "advisory", "Validates game project files after an edit; reports, never denies."
    ),
    "runtime/hooks/code-health/on-agent-correction.py": HookEntry(
        "telemetry", "Logs director corrections and accumulates patterns."
    ),
    "runtime/hooks/code-health/on-quality-score.py": HookEntry(
        "advisory", "Advisory scoring after a milestone."
    ),
    "runtime/hooks/code-health/on-structure-check.py": HookEntry(
        "advisory", "Nudge when a source file is created outside the standard directories."
    ),
    "runtime/hooks/core/on-changelog-nudge.py": HookEntry(
        "advisory", "Reminder to update CHANGELOG.md. Never blocks."
    ),
    "runtime/hooks/core/on-milestone-end.py": HookEntry(
        "telemetry", "Records milestone completion and clears the marker."
    ),
    "runtime/hooks/core/on-milestone-start.py": HookEntry(
        "telemetry", "Writes a milestone marker when a build command opens a milestone."
    ),
    "runtime/hooks/core/on-post-tool-use.py": HookEntry(
        "telemetry", "Token attribution capture after a tool call."
    ),
    "runtime/hooks/core/on-stop-handoff.py": HookEntry(
        "telemetry", "Writes a handoff and recap at a natural stop."
    ),
    "runtime/hooks/core/on-workflow-progress.py": HookEntry(
        "advisory", "Read-only workflow status report."
    ),
    "runtime/hooks/enqueue.py": HookEntry(
        "telemetry", "Append-only event recorder; imports nothing from Dream Studio."
    ),
    "runtime/hooks/meta/on-context-inject.py": HookEntry(
        "advisory", "Injects stored memory entries before a prompt."
    ),
    "runtime/hooks/meta/on-context-threshold.py": HookEntry(
        "advisory", "Context-size reminder; never blocks the prompt."
    ),
    "runtime/hooks/meta/on-first-run.py": HookEntry(
        "advisory", "Welcome and profile-setup prompt."
    ),
    "runtime/hooks/meta/on-memory-ingest.py": HookEntry(
        "telemetry", "Batch-syncs domain tables into memory entries at session end."
    ),
    "runtime/hooks/meta/on-memory-retrieve.py": HookEntry(
        "advisory", "Injects relevant memories into context."
    ),
    "runtime/hooks/meta/on-meta-review.py": HookEntry(
        "telemetry", "Weekly retrospective across recent sessions."
    ),
    "runtime/hooks/meta/on-post-compact.py": HookEntry(
        "telemetry", "Resets context tracking after /compact."
    ),
    "runtime/hooks/meta/on-prompt-route.py": HookEntry(
        "advisory", "Writes a routing block when a prompt matches a skill trigger."
    ),
    "runtime/hooks/meta/on-prompt-validate.py": HookEntry(
        "advisory",
        "Looks at user input for security risks and prints a warning; it has no deny path.",
    ),
    "runtime/hooks/meta/on-pulse.py": HookEntry("advisory", "Cross-project health reminder."),
    "runtime/hooks/meta/on-session-end.py": HookEntry(
        "telemetry", "Closes the session row at Stop."
    ),
    "runtime/hooks/meta/on-session-start.py": HookEntry(
        "telemetry", "Records a new session on the first prompt."
    ),
    "runtime/hooks/meta/on-skill-complete.py": HookEntry(
        "advisory", "Suggests a next skill after a skill runs."
    ),
    "runtime/hooks/meta/on-skill-load.py": HookEntry("telemetry", "Logs skill reads."),
    "runtime/hooks/meta/on-skill-metrics.py": HookEntry(
        "telemetry", "Appends a skill-usage record."
    ),
    "runtime/hooks/meta/on-skill-telemetry.py": HookEntry(
        "telemetry", "Captures skill telemetry at session end."
    ),
    "runtime/hooks/meta/on-token-log.py": HookEntry(
        "telemetry",
        "Appends session token usage. A managed run records usage from the "
        "provider's own report instead (core.verified_runs.spend).",
    ),
    "runtime/hooks/meta/on-tool-activity.py": HookEntry(
        "telemetry", "Rolling snapshot of recent tool calls."
    ),
    "runtime/hooks/quality/on-security-scan.py": HookEntry(
        "advisory", "Pattern check on a file after an edit; reports, never denies."
    ),
    "runtime/dispatch/hooks.py": HookEntry(
        "telemetry", "Generic event dispatcher installed as hooks/dispatch/hooks.py."
    ),
    "emitters/claude_code/run.py": HookEntry(
        "telemetry", "Event emitter installed as hooks/run.py."
    ),
    "hooks/on-commit.py": HookEntry("telemetry", "Git commit hook entry."),
    "hooks/git/pre-push": HookEntry(
        "advisory",
        "Git pre-push hook; the same gates run in CI and with "
        "`py -m core.gates.pre_push`, so it is a convenience copy.",
    ),
}


@dataclass(frozen=True)
class MarketplaceEntry:
    what: str
    #: What a Studio-managed run does with it today.
    in_managed_run: str
    #: Current disposition after the catalog extraction.
    transition_status: str


#: Keys name the former plugin components and the retained interactive hook installer.
MARKETPLACE: dict[str, MarketplaceEntry] = {
    "install-path": MarketplaceEntry(
        "Former Studio marketplace entry (git-subdir dist/plugin).",
        "Not used. A managed run starts its provider itself and loads no plugin of its own choosing.",
        "Retired from Studio; optional industry packs are listed by the private catalog.",
    ),
    "agents": MarketplaceEntry(
        "Former dist/plugin/agents role definitions.",
        "Not passed to the provider: the provider is started with a fixed tool set and no plugin directory.",
        "Moved to the optional catalog, which owns selection and installation.",
    ),
    "skills": MarketplaceEntry(
        "Former dist/plugin/skills skill packs.",
        "Not passed to the provider. The init report's skill, plugin and agent lists are kept verbatim in the run's hashed raw event log, not checked or refused: the CLI loads the operator's own.",
        "Moved to the optional catalog, independently selectable from agents.",
    ),
    ".mcp.json": MarketplaceEntry(
        "Former dist/plugin/.mcp.json with no declared MCP server.",
        "A run is started with --strict-mcp-config and a report with any MCP server is refused as unmediated.",
        "Retired with the Studio marketplace artifact.",
    ),
    "hook-install": MarketplaceEntry(
        "ds integrate install / ds update (settings merge) and sync-plugin-cache.ps1, which place "
        "the hook entries in the operator's Claude settings.",
        "Not consulted. A managed run does not read the operator's hooks.",
        "Retained for interactive Studio integrations while enforcement-hook duties remain open.",
    ),
}


def removable_now(path: str) -> bool:
    """True only when a hook's replacement exists, is proved, and covers the hook's whole duty."""
    entry = HOOKS[path]
    return (
        entry.role == "enforcement"
        and entry.covers_whole_duty
        and entry.replacement is not None
        and bool(entry.proof)
    )


def enforcement_hooks() -> list[str]:
    return sorted(path for path, entry in HOOKS.items() if entry.role == "enforcement")
