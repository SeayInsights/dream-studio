# Migration map: Claude hooks and the plugin install path

Status: updated for the optional catalog extraction. Every row below is checked against the tree by
`tests/unit/test_verified_run_migration_map.py`; the rows are produced from `core/verified_runs/migration_map.py`.

## What this document claims

* A Studio-managed run (`ds verified-run start`) never reads a hook. Admission, the verdict, retries and promotion
  depend only on Studio's own mediation, the evidence record and the checks it ran. A test imports every
  `core/verified_runs` module with the hook locations blocked, and another scans the package for any import or
  mention of a hook script.
* Hooks are classified from their code, not from their names or docstrings. Reading them showed that only
  `on-edit-enforce.py` can deny anything, and what it denies is writing planning state to `.planning/**` on disk.
  `on-stop-enforce.py` still says in its docstring that it blocks a stop; its code only records the would-be block and
  allows the stop. The other work-order check in `on-edit-enforce.py` (`authority_source_edit`) is observe-only.
* **Nothing is removable today.** A hook may be removed only when its replacement covers the hook's whole duty and is
  proved by a test. `on-edit-enforce.py`'s replacement, the workspace write boundary, is a different boundary: it
  does not know the `.planning` convention. The guard fails if the hook leaves either shipped configuration
  (`integrations/targets/claude_code/hooks_template.json`, `hooks/hooks.json`) while that is true.

## Order of migration

1. Implement and test the replacement. Done for the write boundary, the verdict, evidence, spend and review; each is
   cited by a test in the table below. Not done: a Studio rule for the `.planning` convention.
2. Provide a functional entry point. `ds verified-run` exists (start, list, show, capabilities, approve, promote, marker);
   the owner's duplicate override is Python API only, and the Codex adapter does not exist.
3. Only then may an enforcement hook be removed from the shipped configurations, one at a time, with the map entry
   changed in the same commit so the guard sees the change.
4. The Studio Claude marketplace entry (`dist/plugin`, `.claude-plugin/marketplace.json`) was retired. The private
   catalog now offers industry packs separately. Studio can be installed without the catalog, and the catalog can be
   installed without Studio.
5. Bundled agents and skills moved to the private catalog. Its installer owns pack selection and file lifecycle;
   Studio consumes only explicitly selected catalog content. Studio's interactive hook installer remains while its
   enforcement duties are open. A Studio-only install without catalog reviewer cards fails judgment-lane review closed.
6. Dream Command integration comes last, over the documented interface, and only after the standalone path works.

## Hooks

Roles: **enforcement** can deny a tool call or block a stop; **telemetry** records what happened and may stay,
optional; **advisory** adds context or a reminder to an interactive session. Telemetry and advisory hooks have no
replacement because nothing in a managed run consults them.

| Hook script | Role | What it does and what replaces it in a managed run |
|---|---|---|
| `runtime/hooks/meta/on-edit-enforce.py` | enforcement | Its one deny is writing planning state to .planning/** on disk (zero_disk_planning). The work-order requirement it also checks is observe-only in the code. A managed run confines every write to its own clone with WorkspacePolicy, which is a different boundary: it does not know the .planning convention, so that rule is not replaced. Replacement: `core.verified_runs.providers.base:WorkspacePolicy`. |
| `hooks/git/pre-push` | advisory | Git pre-push hook; the same gates run in CI and with `py -m core.gates.pre_push`, so it is a convenience copy. |
| `runtime/hooks/apps/on-game-validate.py` | advisory | Validates game project files after an edit; reports, never denies. |
| `runtime/hooks/code-health/on-quality-score.py` | advisory | Advisory scoring after a milestone. |
| `runtime/hooks/code-health/on-structure-check.py` | advisory | Nudge when a source file is created outside the standard directories. |
| `runtime/hooks/core/on-changelog-nudge.py` | advisory | Reminder to update CHANGELOG.md. Never blocks. |
| `runtime/hooks/core/on-workflow-progress.py` | advisory | Read-only workflow status report. |
| `runtime/hooks/meta/on-context-inject.py` | advisory | Injects stored memory entries before a prompt. |
| `runtime/hooks/meta/on-context-threshold.py` | advisory | Context-size reminder; never blocks the prompt. |
| `runtime/hooks/meta/on-first-run.py` | advisory | Welcome and profile-setup prompt. |
| `runtime/hooks/meta/on-memory-retrieve.py` | advisory | Injects relevant memories into context. |
| `runtime/hooks/meta/on-prompt-dispatch.py` | advisory | UserPromptSubmit dispatcher for context injection, routing and reminders. |
| `runtime/hooks/meta/on-prompt-route.py` | advisory | Writes a routing block when a prompt matches a skill trigger. |
| `runtime/hooks/meta/on-prompt-validate.py` | advisory | Looks at user input for security risks and prints a warning; it has no deny path. |
| `runtime/hooks/meta/on-pulse.py` | advisory | Cross-project health reminder. |
| `runtime/hooks/meta/on-skill-complete.py` | advisory | Suggests a next skill after a skill runs. |
| `runtime/hooks/quality/on-security-scan.py` | advisory | Pattern check on a file after an edit; reports, never denies. |
| `emitters/claude_code/run.py` | telemetry | Event emitter installed as hooks/run.py. |
| `hooks/on-commit.py` | telemetry | Git commit hook entry. |
| `runtime/dispatch/hooks.py` | telemetry | Generic event dispatcher installed as hooks/dispatch/hooks.py. |
| `runtime/hooks/code-health/on-agent-correction.py` | telemetry | Logs director corrections and accumulates patterns. |
| `runtime/hooks/core/on-milestone-end.py` | telemetry | Records milestone completion and clears the marker. |
| `runtime/hooks/core/on-milestone-start.py` | telemetry | Writes a milestone marker when a build command opens a milestone. |
| `runtime/hooks/core/on-post-tool-use.py` | telemetry | Token attribution capture after a tool call. |
| `runtime/hooks/core/on-stop-handoff.py` | telemetry | Writes a handoff and recap at a natural stop. |
| `runtime/hooks/enqueue.py` | telemetry | Append-only event recorder; imports nothing from Dream Studio. |
| `runtime/hooks/meta/on-edit-dispatch.py` | telemetry | PostToolUse dispatcher for edit observers (correction log, game validation, security pattern scan, structure nudge). Observes after the edit. |
| `runtime/hooks/meta/on-memory-ingest.py` | telemetry | Batch-syncs domain tables into memory entries at session end. |
| `runtime/hooks/meta/on-meta-review.py` | telemetry | Weekly retrospective across recent sessions. |
| `runtime/hooks/meta/on-post-compact.py` | telemetry | Resets context tracking after /compact. |
| `runtime/hooks/meta/on-session-end.py` | telemetry | Closes the session row at Stop. |
| `runtime/hooks/meta/on-session-start.py` | telemetry | Records a new session on the first prompt. |
| `runtime/hooks/meta/on-skill-load.py` | telemetry | Logs skill reads. |
| `runtime/hooks/meta/on-skill-metrics.py` | telemetry | Appends a skill-usage record. |
| `runtime/hooks/meta/on-skill-telemetry.py` | telemetry | Captures skill telemetry at session end. |
| `runtime/hooks/meta/on-stop-dispatch.py` | telemetry | Stop dispatcher for session-end recording and reminders. |
| `runtime/hooks/meta/on-stop-enforce.py` | telemetry | Records session-end authority writes. Its docstring still says it blocks a stop; the code only records the would-be block and allows the stop. A managed run decides whether a completion claim is supported from recorded checks and the captured tree (core.verified_runs.verdict:decide), not from this. |
| `runtime/hooks/meta/on-token-log.py` | telemetry | Appends session token usage. A managed run records usage from the provider's own report instead (core.verified_runs.spend). |
| `runtime/hooks/meta/on-tool-activity.py` | telemetry | Rolling snapshot of recent tool calls. |

## Former plugin install path and retained hook installer

| Plugin function | In a managed run | Current disposition |
|---|---|---|
| `install-path`: Former Studio marketplace entry at dist/plugin. | Not used. A managed run starts its provider itself and loads no plugin of its own choosing. | Retired from Studio; optional industry packs are listed by the private catalog. |
| `agents`: Former dist/plugin/agents role definitions. | Not passed to the provider: the provider is started with a fixed tool set and no plugin directory. | Moved to the optional catalog, which owns selection and installation. |
| `skills`: Former dist/plugin/skills skill packs. | Not passed to the provider. The init report's skill, plugin and agent lists are kept verbatim in the run's hashed raw event log, not checked or refused: the CLI loads the operator's own. | Moved to the optional catalog, independently selectable from agents. |
| `.mcp.json`: Former dist/plugin/.mcp.json with no declared MCP server. | A run is started with --strict-mcp-config and a report with any MCP server is refused as unmediated. | Retired with the Studio marketplace artifact. |
| `hook-install`: ds integrate install / ds update (settings merge) and sync-plugin-cache.ps1, which place the hook entries in the operator's Claude settings. | Not consulted. A managed run does not read the operator's hooks. | Retained for interactive Studio integrations while enforcement-hook duties remain open. |

## What this does not establish

* That the hooks, as installed on any machine, are the ones in these files. The installer merges them into the
  operator's settings, which this audit did not read.
* That removing any hook is safe for interactive sessions. Only managed runs are covered by a replacement.
* Anything about the catalog repository's contents.
