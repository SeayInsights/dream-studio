# Provider capability map for Studio-managed runs

Status: draft, written 2026-12-20 for work order 06e78dfc (milestone 2492d68c).

What Dream Studio can observe and control in a provider it wraps, one row per capability per provider. Every row
carries the kind of evidence behind it, a source and an evidence date. A row that no run, schema or help
output has confirmed says `unverified`; it is never filled in from memory. `tests/unit/test_verified_run_docs.py`
fails when a row has no source, no date or an unknown status, or when a capability is missing for one provider.

Versions read: Claude Code 2.1.331 (`claude --version`, 2026-12-20; the measured records below used 2.1.322) and
codex-cli 0.154.0 (`codex --version`, 2026-12-20; the same version the records used).

The evidence date is when the run was recorded, or when the schema or help output was read. For an `unverified`
row it is the date the question was last checked. Where a row also cites help or schema read later, the source says so.

## Status values

| Status | Meaning |
|---|---|
| verified-by-run | A recorded run of the real CLI showed it. The source names the record and its date. |
| verified-by-schema | The installed CLI's own generated protocol schema contains it. Shows the field exists, not what a run puts in it. |
| verified-by-help | The installed CLI's `--help` lists it today. Shows the flag exists, not what it does. |
| reported | A Dream Command record states it and this work order did not re-run it. |
| unverified | Nothing read or run confirms it. The row says what would. |

A citation is checked for whether it supports the claim in the row, not only for whether the quoted record exists.
Where a record measured something narrower than the row says (one run, one machine), the finding says so.

## Capabilities

| Capability | Provider | Finding | Status | Source | Evidence date |
|---|---|---|---|---|---|
| Machine-readable event stream | Claude Code | `claude -p --input-format stream-json --output-format stream-json --verbose --include-partial-messages` prints one JSON line per event: `system` `init`, `stream_event` text deltas, `assistant`, `result`. A vendor can add line kinds without notice, so an unknown kind is kept, not treated as an error. | verified-by-run | dream-command docs/adr/0018-claude-backend-over-stream-json.md findings 1 and 2 (Claude 2.1.322) | 2026-11-23 |
| Machine-readable event stream | Codex | `codex app-server` speaks JSON-RPC over stdio: `initialize`, `thread/start`, `turn/start`, then `turn/*`, `item/*` and `hook/*` notifications. `codex exec --json` also exists; its event shape was not examined. | verified-by-run | dream-command docs/adr/0016-agent-backend-spike.md and 0020-codex-backend-over-app-server.md; protocol names re-confirmed in `codex app-server generate-json-schema` output read 2026-12-20 | 2026-11-19 |
| Approvals answered by the host | Claude Code | With `--permission-prompt-tool stdio` the CLI prints a `control_request` of subtype `can_use_tool` (tool name and input) and waits for a `control_response` with allow or deny. With no prompt tool, a tool that needs permission does not run and the turn ends normally. Only tools that need permission under the mode and rules produce a request. | verified-by-run | dream-command docs/adr/0018 findings 4 and 5 (Claude 2.1.322) | 2026-11-23 |
| Approvals answered by the host | Codex | The server sends `item/commandExecution/requestApproval` and `item/fileChange/requestApproval` as requests; the host answers `accept`, `acceptForSession`, `decline` or `cancel`. With policy `untrusted` and a read-only sandbox, all seven sampled commands on Windows came as requests. | verified-by-run | dream-command docs/adr/0020 findings 5, 7, 8 and 11 (codex-cli 0.154.0, one Windows machine) | 2026-12-14 |
| Actions that never reach an approval | Claude Code | A tool allowed by the user's allow rules or by the permission mode runs with no request, so a host that only answers requests does not see it. The size of that set for a given configuration was not measured. | reported | dream-command docs/adr/0018 decision "the owner's own settings decide everything else" | 2026-11-23 |
| Actions that never reach an approval | Codex | A command Codex itself judges safe (for example a file read) runs with no request. On the sampled Windows server none of seven commands was judged safe, so the case was not seen on a real server. | reported | dream-command docs/adr/0020 "Cannot" section and finding 11 | 2026-12-14 |
| What a command does after it starts | Claude Code | The stream reports the command line and its result, not the processes it starts, the files it touches or the network it calls. | unverified | none read; confirm with a run whose command spawns a child and writes outside the workspace (work order 77a27fa9) | 2026-12-20 |
| What a command does after it starts | Codex | Same question for `commandExecution` items: the item carries the command, not its side effects. | unverified | none read; confirm with the same run (work order d80625e7) | 2026-12-20 |
| Provider-side hooks | Claude Code | Hooks run in stream-json mode and a `PreToolUse` hook returning `permissionDecision: "deny"` stopped the tool (one run of each of two scenarios). How a hook that is slow, crashes or cannot start fails was not tested. `--bare` skips hooks and settings can change them. | verified-by-run | dream-command docs/adr/0016-agent-backend-spike.md "Hooks in stream-json mode" and "What it did not measure"; `claude --help` (2.1.331, read 2026-12-20) for `--bare` | 2026-11-19 |
| Provider-side hooks | Codex | The protocol has `hook/started` and `hook/completed` notifications. Whether a Codex hook can deny an action was not measured. `codex exec --help` lists `--dangerously-bypass-hook-trust`. | verified-by-schema | `codex app-server generate-json-schema` (ServerNotification.json) and `codex exec --help`; dream-command docs/adr/0016 "What it did not measure" | 2026-12-20 |
| Permission modes and bypass flags | Claude Code | `--permission-mode`, `--dangerously-skip-permissions` and `--allow-dangerously-skip-permissions` exist. A wrapper must never pass them. Whether settings found inside the workspace can raise permissions on their own was not tested. | verified-by-help | `claude --help` (2.1.331) | 2026-12-20 |
| Permission modes and bypass flags | Codex | `--sandbox`, `--dangerously-bypass-approvals-and-sandbox` and `--dangerously-bypass-hook-trust` exist, and `thread/start` can carry `danger-full-access`. A wrapper must never pass them. | verified-by-help | `codex exec --help` (0.154.0); dream-command docs/adr/0020 decision 14 | 2026-12-20 |
| Model, version and configuration reporting | Claude Code | The `init` event of a real run (2.1.331, model alias `haiku`) reported `claude_code_version`, the resolved `model` (`claude-haiku-5-5`), `permissionMode` (`default`), the exact tool list requested with `--tools` (five file tools), an empty `mcp_servers` and empty `slash_commands` and `skills`. It also listed the user's installed plugins and user-level agents: `--tools` limits what the model can call, it does not stop the CLI loading the operator's plugins and agents, whose own hooks may therefore still run. Not yet checked: whether `--setting-sources` removes them. | verified-by-run | `tests/install_checks/test_verified_run_claude_real.py` and one probe run, one machine, `init` read in full (work order 77a27fa9) | 2026-12-20 |
| Model, version and configuration reporting | Codex | `model/list` gives the models the account can use. The configured default can be refused for the account: the server answered 400 and the turn ended `turn/completed` with status `failed`, no text. Servers named in `~/.codex/config.toml` start unless each is disabled with `-c mcp_servers.<name>.enabled=false`. | verified-by-run | dream-command docs/adr/0016 results 4 and 5 (one machine) | 2026-11-19 |
| Token usage and cost | Claude Code | The `result` line of a real run (2.1.331) carried input, output, cache-read and cache-creation token counts and `total_cost_usd` (0.25 cents for a two-call edit on `haiku`), with the model's `costBasis` `list`: the cost is the CLI's list-price computation, not an amount billed to the account. Studio records it as reported-by-provider and never as billed. Whether a subscription login is billed per token was not measured. | reported | `tests/install_checks/test_verified_run_claude_real.py` (one machine) and dream-command docs/adr/0016-agent-backend-spike.md "Method" | 2026-12-20 |
| Token usage and cost | Codex | The protocol schema names token usage in `ServerNotification.json` and has `GetAccountTokenUsageResponse`. What a real run puts in those fields was not read. | verified-by-schema | `codex app-server generate-json-schema` | 2026-12-20 |
| Session resume | Claude Code | `--session-id <uuid>` and `--resume <id>` in the same folder continued a conversation; `--resume` of an id with no history failed with a message; `--no-session-persistence` leaves no session. | verified-by-run | dream-command docs/adr/0018 finding 6 (Claude 2.1.322) | 2026-11-23 |
| Session resume | Codex | A thread id is made by the server; `thread/resume` by id works; a name set on a thread did not find a thread with no turn in it. | verified-by-run | dream-command docs/adr/0020 finding 2 | 2026-12-14 |
| Containment by the provider itself | Claude Code | Whether the CLI offers a filesystem or network sandbox, and whether one is enabled in non-interactive mode, was not examined. Dream Studio must not assume one. | unverified | none read; confirm in the capability research of work order ee9f8328 | 2026-12-20 |
| Containment by the provider itself | Codex | On the owner's Windows machine no Codex sandbox ran a shell: five runs ended with the command not run and a `CryptUnprotectData` failure, so only `danger-full-access` ran commands. Elsewhere unknown. | verified-by-run | dream-command docs/adr/0020 finding 13 (codex-cli 0.154.0, one machine) | 2026-12-14 |
| Environment a child inherits | Claude Code | A child inherits the parent's environment; 16 `CLAUDE*` variables set by a parent Claude Code session change the child's behavior, so the wrapper builds the environment instead of passing its own. | verified-by-run | dream-command docs/adr/0016 result 7 | 2026-11-19 |
| Environment a child inherits | Codex | The wrapper gives the process an allow-list of names, so no key or token of the wrapper reaches it. That is Dream Command's design, not a Codex property. | reported | dream-command docs/adr/0020 decision 9 | 2026-12-14 |
| Non-interactive mode | Claude Code | `-p` with the stream-json flags above; the process ends by itself when its input closes. | verified-by-run | dream-command docs/adr/0018 finding 1 | 2026-11-23 |
| Non-interactive mode | Codex | `codex exec` and `codex app-server` both run without a terminal. | verified-by-help | `codex exec --help`, `codex app-server --help` (0.154.0) | 2026-12-20 |

## What this map does not settle

- Every `unverified` row is a question a later work order answers by running the provider (77a27fa9 for Claude Code,
  d80625e7 for Codex, ee9f8328 for containment). Until then Dream Studio treats the answer as the more permissive one
  when it decides what to report as a coverage gap.
- All measured rows come from one Windows machine and one account. A different platform may differ.
- A single run of a scenario shows that a behavior can happen, not how often.
