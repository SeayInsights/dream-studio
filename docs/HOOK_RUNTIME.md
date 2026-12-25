# Hook Runtime Authority

The current repository pre-push gate policy is `canonical/policies/pre-push.yaml`.
The dated entries below describe the path used when each change was made.

Authored workflow templates now live in the optional `dream-agent-skills` catalog.
Studio's workflow registry reads that catalog when attached and returns an empty list
otherwise. This source move does not change hook registration or handler execution;
the pre-push policy remains a Studio harness policy.

Phase 5.4A — Hook Runtime Reliability audit and classification.

**2026-06-10 (WO-CONSTITUTION-GATES):** Four dependency rule gates added to `canonical/workflows/pre-push.yaml`:
`rule1-adapters-no-authority`, `rule2-projections-readonly`, `rule3-cli-business-state-writer` (advisory), `rule4-ingestor-sole-event-writer`.
These enforce the layer boundary rules documented in `docs/reference/layer-map.md`.

**2026-06-14 (WO-LESSONS-DB-UNIFY):** `on-agent-correction` hook (via `core/learning/correction_patterns.py`) and `on-milestone-end` hook (via `core/utils/milestone.py`) and `on-context-threshold` (via `control/context/handoff.py`) now call `insert_lesson()` to write to `raw_lessons` in studio.db instead of writing draft-lesson .md files. Hook behavior (trigger conditions, inputs) is unchanged; only the output sink changed from filesystem to SQLite. The `on-pulse` hook (via `interfaces/cli/pulse_collector.py`) now reads `pending_drafts` count from `get_pending_lessons()` (DB query) rather than globbing the meta/draft-lessons/ directory.

## Hook Authority Model

### Canonical (active, authoritative)

| File | Role |
|------|------|
| `hooks/hooks.json` | Claude Code hook registration config |
| `hooks/run.py` | Cross-platform hook launcher used by hook registration |
| `hooks/run.sh` | Bash hook launcher (macOS/Linux/Git Bash) |
| `hooks/run.cmd` | Windows cmd hook launcher |
| `runtime/hooks/{pack}/` | Canonical handler directory |
| `control/execution/dispatch_tracking.py` | Dispatcher execution engine |
| `control/execution/dispatch_helpers.py` | Dispatcher helper functions |

### Orphaned / Phase 6C Candidates

| File | Status |
|------|--------|
| `runtime/hooks/on-startup-health.py` | Root-level, not in any pack — not reachable via dispatchers |
| `runtime/hooks/on-periodic-health.py` | Root-level, not in any pack — not reachable via dispatchers |
| `runtime/hooks/meta/on-skill-gate.py` | Orphaned — not wired through dispatch |

### Removed in Phase 6B/6C

| Item | Phase |
|------|-------|
| `hooks/handlers/on-session-resume.py` | 6B Wave 4 — dead import |
| `hooks/lib/__init__.py`, `hooks/lib/paths.py` | 6C Wave 1 — compat shims removed |
| `runtime/hooks/*/_legacy.py` (28 files) | 6B Wave 4 — fallback handlers |
| `hooks/on-startup.py` | 6B Wave 4 — dead handler |

## Hook Execution Flow

```
Claude Code event (e.g., UserPromptSubmit)
  → hooks/hooks.json registers command
  → hooks/run.py <dispatcher-name>
  → run.py searches: runtime/hooks/{core,quality,analyze,domains,meta}/
  → finds dispatcher (e.g., on-prompt-dispatch.py)
  → dispatcher imports sub-handlers via dispatch_tracking.run_handlers()
  → each sub-handler's main() called sequentially with shared stdin payload
```

`hooks/hooks.json` must not depend on bare shell expansion of
`${CLAUDE_PLUGIN_ROOT}`. Registered commands resolve `hooks/run.py` from
`CLAUDE_PLUGIN_ROOT`, the current repo root, or a repo descendant. This keeps a
fresh `UserPromptSubmit` from failing before Dream Studio's own launcher can
resolve the plugin root.

### From an installed app (module mode)

The flow above is the checkout's. A Claude Code config root installed from the app
`ds self-install` builds (`docs/operations/installed-adapter-runtime.md`) runs no
launcher and no copied file. settings.json holds

```
"<home>/app/current/venv/Scripts/python.exe" -I -X utf8 -m runtime.dispatch.hooks <Event>
```

and the two blocking hooks run as `-m runtime.hooks.meta.on-edit-enforce` and
`-m runtime.hooks.meta.on-stop-enforce`. `-I` keeps the project's working directory
(often a Dream Studio checkout) off `sys.path`, so the app's packages are the ones
imported; `-X utf8` keeps a non-ASCII payload from failing on the console code page.
The dispatcher finds its handlers inside the installed packages, and each handler that
runs writes its line to `<home>/state/hook-timing.jsonl` as in a checkout. Nothing is
copied into `<config_root>/hooks` and no `.ds-source-root` is written.

Moving a root from files mode to module mode retires the old copies without deleting
them, because a session started before the install still calls the old paths. Each
recorded entry script becomes a stub: `run.py` and `dispatch/hooks.py` exit 0 and ask
for a session restart; `on-edit-enforce.py` and `on-stop-enforce.py` hand the call to
the installed module with the same stdin and arguments and return its output and exit
code, so enforcement stays on in those sessions. No later install deletes them (none
can know that every such session has ended);
`ds integrate install claude_code --config-root <root> --purge-retired-hooks --execute`
removes the whole recorded tree. `ds doctor` counts the stubs as retired, not stale.
Old Dream Studio commands are recognised by exact shape (a Python
interpreter running a Dream Studio hook module, or a Dream Studio hook file under this
root's `hooks/`) and replaced; any other hook in settings.json is left alone.
`setup_hooks.hook_identity` treats the module and file spellings of one hook as the
same hook, so a merge never registers both. A files-mode install from a checkout into a
home that has an installed app is refused.

When the home has had an install and its authority is missing, empty or not a SQLite
database, the dispatcher runs no handler for `UserPromptSubmit` or `SessionStart`: it
prints the restore guidance (inside `<dream-studio-authority-lost>`) instead, so a
session is never told the onboarding banner or a HEALTHY pulse over a lost authority.
The authority-centred `ds` commands (`project`, `work-order`, `escalation`, `pulse`,
`validate`, `migrate` and the rest) refuse the same way and exit 1.

On Windows, `hooks/run.cmd` must capture its own script directory before
shifting arguments. Codex app and other adapter surfaces may invoke
`UserPromptSubmit` from a workspace outside the Dream Studio repo; the launcher
must resolve `runtime\hooks\...` from the launcher path, not from the adapter
current working directory.

## Registered Hooks (from hooks.json)

| Event | Handler | Pack Location |
|-------|---------|--------------|
| PreToolUse (Edit\|Write\|MultiEdit\|NotebookEdit) | `on-edit-enforce` | meta (direct, blocking) |
| UserPromptSubmit | `on-prompt-dispatch` | meta (dispatcher) |
| Stop | `on-stop-dispatch` | meta (dispatcher) |
| Stop | `on-stop-enforce` | meta (direct, blocking) |
| PostCompact | `on-post-compact` | meta (direct) |
| PostToolUse (Skill) | `on-skill-metrics` | meta (direct) |
| PostToolUse (Skill) | `on-skill-complete` | meta (direct) |
| PostToolUse (Edit\|Write) | `on-edit-dispatch` | meta (dispatcher) |
| PostToolUse (Read) | `on-skill-load` | meta (direct) |
| PostToolUse (default) | `on-tool-activity` | meta (direct) |
| PostToolUse (*) — token attribution | `on-post-tool-use` | core (direct, settings.json) |

The `on-post-tool-use` hook is registered via `~/.claude/settings.json` (matcher: `*`), not through `hooks/hooks.json`. It delegates to `core.telemetry.token_capture.handle_post_tool_use()` and emits a `token.consumed` canonical event per tool invocation. Always exits 0.

Production readiness is not an implicit hook execution path. Hook telemetry may
be evidence for readiness, and future approved hooks may emit readiness-related
facts, but readiness control execution and SQLite persistence remain owned by
the `production-readiness` workflow and explicit runtime authorization.

## SQLite Enforcement Hooks (blocking, direct-entry)

`on-edit-enforce` (PreToolUse) and `on-stop-enforce` (Stop) are the only
BLOCKING hooks in the runtime. They are registered as dedicated hooks.json /
hooks_template.json entries — never through the dispatchers — because
`dispatch_tracking.run_handlers()` swallows handler stdout and the dispatcher
always exits 0; a deny/block decision must own its process stdout for Claude
Code to parse it.

- `on-edit-enforce` denies Edit/Write to product source inside a registered
  project (`business_projects.project_path` match) when the project has no
  `in_progress` work order in the authority; the deny reason names the exact
  `ds work-order start <id>` command. It also denies **all** disk writes to
  `.planning/**` (incl. `personal/`) — that working state is `docstore_only`
  under WO-FILESDB-P3 (zero-disk), authored in files.db via
  `ds files write --category planning`, never on disk. Allowed edits are
  recorded to `~/.dream-studio/state/enforce/<session_id>.json`.
- `on-stop-enforce` blocks the Stop at most once per session when recorded
  product-source edits have no authority write (task.completed /
  work_order.closed event OR fresh done-task / closed-WO row — both directions
  of spool/projection lag are accepted), or when a documentation artifact
  (`docs/**`) lacks a `ds_files` record in files.db at least as fresh as the
  session's last edit to it (remediation: `ds files add`). `.planning/**` is
  never seen here — it is denied on disk at edit time (above).

`classify_path` returns four kinds: `source` (needs an in_progress WO),
`doc` (`docs/**`; must be registered in files.db), `docstore_only`
(`.planning/**`; disk writes denied — docstore is the only home), and `exempt`
(`.git`/`.claude`/caches; never denied, never tracked).

Shared logic lives in `runtime/lib/enforcement.py`. Both hooks fail open on
every error path (broken DB disables enforcement, never editing) and honor
`stop_hook_active`. `runtime/lib/` is carried by both projections (repo
`.claude/hooks/runtime/lib/` via `step_sync_hook_projection`, installed
`~/.claude/hooks/runtime/lib/` via the installer) with `.ds-source-root` as the
repo-import fallback. Gate tests: `tests/unit/test_enforce_sqlite_hooks.py`,
`tests/integration/test_enforcement_tiers.py`.

`on-edit-enforce` also has a complete native port, `runtime/hooks/enforce-native`
(binary `ds-enforce`), same fallback contract as the native PostToolUse enqueuer
(`runtime/hooks/enqueue-native`, binary `ds-enqueue`): optional,
`cargo build --release` produces it, `interfaces/cli/setup_hooks.py::resolve_hook_command`
prefers it over the Python bootstrap when present and falls back to Python otherwise
(`hook_identity` treats the two spellings as one hook so the installer never registers
both). It reads the authority via `rusqlite` (bundled SQLite, no system dependency),
writes session state and `hookq.jsonl` itself (`runtime/hooks/enqueue-native`'s
path/framing helpers, now a small library the enforce crate links rather than a fourth
hand-copy), and is checked against the same table `tests/unit/test_enforce_decision_parity.py`
pins for the pure decision functions. No fail-open, tier, or dispatch semantics differ
between the two implementations — only the language and the removed Python interpreter
startup cost.

### Graduated enforcement tiers (WO-ENFORCE-TIERS)

Enforcement is **not** binary. A team that did not build the substrate should not
meet a denied edit as its first experience. `runtime/lib/enforcement.py::resolve_tier`
resolves one of four tiers, least → most intrusive:

| Tier | Behavior |
|------|----------|
| `off` | Enforcement and its telemetry are entirely disabled. |
| `observe` | Record what WOULD have been denied (the same reason + remediation command the `enforce` tier emits), then **allow** the action. |
| `warn` | `observe`, and additionally surface the message (on the hook's stderr), then **allow**. |
| `enforce` | Block the action — the historical behavior. |

**Resolution / escape hatch.** The legacy `DS_ENFORCE=0` switch still works and is
**equivalent to `off`** (it disables enforcement and its telemetry). Otherwise the
tier comes from `DS_ENFORCE_TIER` ∈ {`off`,`observe`,`warn`,`enforce`}. An unset or
unrecognized value defaults to `enforce` — enforcement stays on by default, and only
an explicit, recognized tier lowers it. The fail-open invariant holds at every tier:
a broken authority DB or a failed import yields no enforcement, never a blocked edit.

**Adoption path.** Run `DS_ENFORCE_TIER=observe` for a week, then
`ds enforce report` to see exactly what would have been blocked and by which rule
(the observe records ride the existing `system.hook.execution.logged` canonical event
via `trigger_context`; no new table). Once the team has seen the data, escalate
`observe → warn → enforce`. `ds enforce tier` prints the currently resolved tier.

### Grader provider selection (verification plane)

The other operator override alongside `DS_ENFORCE`: which LLM provider grades each
WO-verify role. Selection is resolved by `config/grader_profiles.py`
(`resolve_grader_profile(role)`) with this precedence, highest first:

1. `DS_GRADER_STUB` — path to a stub grader script (headless/CI; dominates so verify
   and the conformance suite run with no vendor CLI present).
2. an explicit CLI flag value (`ds grader profiles --grader-profile "<argv>"`).
3. the per-role env override `DS_GRADER_PROFILE_<ROLE>` (shlex argv), e.g.
   `DS_GRADER_PROFILE_CORRECTNESS="my-grader --grade"`.
4. a per-role (or `default`) entry in the config file at `DS_GRADER_PROFILE_CONFIG`.
5. the built-in registry default in `config/grader_profiles.py`.

If none resolves, selection **fails closed** (`UnresolvableGraderProfile`) with a
message naming the exact keys to set — it never silently spawns an unresolved provider.
Inspect the resolved role→provider mapping before running verify with
`ds grader profiles`. Spawn is provider-neutral via `core/adapters/grader_runner.py`.

### Skill model tier selection

The third operator override alongside `DS_ENFORCE` and the grader profiles: which model
tier a skill mode asks for. Resolved by `config/skill_profiles.py`
(`resolve_skill_model(specifier)`) with this precedence, highest first:

1. `DS_SKILL_MODEL_STUB` — pins every mode to one tier (headless/CI, so a matrix does not
   fan out across three tiers).
2. an explicit `override` argument from a caller that already knows what it wants.
3. the per-mode env override `DS_SKILL_MODEL_<PACK>_<MODE>`, punctuation normalised to
   underscores — `security:review` reads `DS_SKILL_MODEL_SECURITY_REVIEW`.
4. a per-specifier (or `default`) entry in the JSON file at `DS_SKILL_MODEL_CONFIG`.
5. the mode's `config.yml` `model_tier`.
6. the mode card's `model_preference` in `SKILL.md` frontmatter.
7. `sonnet`.

Levels 5 and 6 are ordered deliberately. `config.yml` is what resolution read before this
chain existed, and 11 of the 34 modes that declare a tier in both places disagree — promoting
the card would have dropped `core:think` from opus to sonnet. Keeping `config.yml` first
leaves those 34 resolving unchanged and gives the card a job on the 18 modes that declare a
tier nowhere else.

Unlike the grader chain this **resolves** rather than failing closed: a grader role with no
provider cannot run at all, while a mode with no declared tier has a sane default. It does
refuse a tier value it does not recognise, from any source, naming the key to fix. Every
resolution reports its `source`, so `ds skill list` shows which of the six levels decided a
tier rather than leaving it to guesswork.

## Dispatcher Sub-Handler Mapping

### on-prompt-dispatch (UserPromptSubmit)
1. `on-prompt-validate` — runtime/hooks/meta
2. `on-session-start` — runtime/hooks/meta
3. `on-first-run` — runtime/hooks/meta
4. `on-memory-retrieve` — runtime/hooks/meta
5. `on-context-inject` — runtime/hooks/meta
6. `on-prompt-route` — runtime/hooks/meta
7. `on-milestone-start` — runtime/hooks/core
8. `on-context-threshold` — runtime/hooks/meta
9. `on-pulse` — runtime/hooks/meta

`on-prompt-route` routes Studio commands from `core/skills/command_triggers.py`
even when no catalog is attached.
It does not suggest catalog skills merely because the catalog package is installed;
the provider discovers the role packs the operator selected. The legacy behavior
of routing every catalog skill trigger requires the explicit
`DREAM_STUDIO_ROUTE_CATALOG_SKILLS=1` override. `DS_ROUTING=0` disables the handler.

### on-stop-dispatch (Stop)
1. `on-session-end` — runtime/hooks/meta
2. `on-stop-handoff` — runtime/hooks/core
3. `on-quality-score` — runtime/hooks/code-health
4. `on-skill-telemetry` — runtime/hooks/meta
5. `on-milestone-end` — runtime/hooks/core
6. `on-token-log` — runtime/hooks/meta
7. `on-meta-review` — runtime/hooks/meta
8. `on-workflow-progress` — runtime/hooks/core
9. `on-changelog-nudge` — runtime/hooks/core
10. `on-memory-ingest` — runtime/hooks/meta (18.4.5: batch-syncs reg_gotchas/raw_lessons/corrections/decisions into memory_entries; 300s cooldown; writes ~/.dream-studio/state/memory-ingest-last-run.json; emits memory.ingested canonical event)

### on-edit-dispatch (PostToolUse Edit|Write)
1. `on-agent-correction` — runtime/hooks/code-health
2. `on-game-validate` — runtime/hooks/apps
3. `on-security-scan` — runtime/hooks/quality
4. `on-structure-check` — runtime/hooks/code-health

## Handlers NOT Invoked by hooks.json or Dispatchers

These exist in runtime/hooks/ but are not reachable via any registered hook:

| Handler | Pack | Risk |
|---------|------|------|
| `on-skill-gate` | meta | Low — HK-6, defined but never invoked |
| `on-startup-health` | (root) | Low — root-level, not in pack search path |
| `on-periodic-health` | (root) | Low — root-level, not in pack search path |

## Silent Failure Classification

| Category | Handlers | Risk |
|----------|----------|------|
| Safe telemetry (silent ok) | on-skill-metrics, on-token-log, on-tool-activity | Low |
| Safe advisory (silent ok) | on-skill-complete, on-skill-load, on-skill-gate | Low |
| Risky operational (should log) | on-session-start, on-session-end, on-stop-handoff | Medium |
| Should warn | on-context-threshold, on-pulse | Medium |
| Unchanged for now | All — dispatcher-level try/except/pass is Phase 6 scope | — |

## Timeout Risk Classification

| Risk | Handlers | Reason |
|------|----------|--------|
| May block (subprocess) | on-changelog-nudge, on-quality-score | Calls subprocess (git) |
| May block (DB) | on-session-start, on-session-end, on-stop-handoff, on-pulse | SQLite writes |
| Safe (no IO) | All advisory/nudge handlers | Pure stdout output |
| Recommendation | Timeout enforcement belongs in dispatcher wrapper or run.sh, not individual handlers | Phase 6 scope |

## External Service / Local-First Classification

| Handler | External? | Classification |
|---------|-----------|---------------|
| on-pulse_legacy | References Playwright | Legacy only, opt-in, not default |
| All other handlers | No external calls | Local-only |
| Entire active hook set | No network calls | Local-first compliant |

## Phase 5.4A Changes

1. Fixed dispatcher paths: `packs/*/hooks/` → `runtime/hooks/*/` in three dispatchers
2. Added hook runtime tests (test_hook_runtime_reliability.py)
3. Created this documentation

## Phase 6 Recommendations

1. Remove all `*_legacy.py` files (20 files)
2. Remove dead `hooks/handlers/on-session-resume.py`
3. Remove dead root-level `on-startup-health.py` and `on-periodic-health.py` (or move into a pack)
4. Evaluate whether `on-skill-gate` should be wired into hooks.json
5. Add structured logging to replace silent `except: pass` in dispatchers
6. Evaluate timeout enforcement in `run_handlers()`
7. ~~Remove `hooks/lib/` compat shims~~ (done in Phase 6C Wave 1)

<!-- Last reviewed 2026-05-20 — repo-wide `py -m black .` formatting applied; no behavior or policy change required here. -->

<!-- Last reviewed 2026-05-20 — A3: `control/execution/workflow/runner.py:_invoke_skill` no longer self-shells via `subprocess.run(['ds','skill','invoke', specifier])`; instead it calls `core.skills.invocation.load_skill_content` + `record_skill_invocation` directly in-process. ~40x faster per node, tracebacks intact, mockable. dry_run path unchanged. No policy or contract change here. -->
<!-- Last reviewed 2026-05-20 — B.3: git pre-push hook + installer wiring landed. `ds workflow run pre-push --non-interactive` dispatches deterministic gates; `ClaudeCodeInstaller.git_repo_root` opt-in plants `<repo>/.git/hooks/pre-push`. No policy or contract change in this doc. -->
<!-- Last reviewed 2026-05-22 — TA3: `runtime/hooks/core/on-post-tool-use.py` added. Registered via settings.json PostToolUse matcher:*; emits token.consumed canonical events. Added to Registered Hooks table above. -->

<!-- Last reviewed 2026-05-28 — 18.4.4 Chain 7: `runtime/hooks/meta/on-context-inject.py` added to UserPromptSubmit HANDLERS list in on-prompt-dispatch.py (position after on-memory-retrieve). Queries memory_entries via FTS5 and injects relevant gotchas/lessons as <project-memory> XML block to stdout. Fail-open. 24-hour dedup via intelligence_surfaced_at field. No additionalContext JSON — uses same stdout pattern as on-memory-retrieve.py. -->

<!-- Last reviewed 2026-07-19 — WO-AUTOACT-B: `runtime/hooks/meta/on-prompt-route.py` added to the UserPromptSubmit HANDLERS list in on-prompt-dispatch.py (position after on-context-inject) and to the packs.yaml meta hook list. Matches the prompt against pack trigger keywords (packs.yaml modes + mode metadata.yml, longest-first) and injects a <dream-studio-routing> directive naming the Skill(skill=..., args=<mode>) to invoke — the "push" half of ds-* auto-activation. Fail-open; DS_ROUTING=0 disables. Same stdout pattern as on-context-inject.py. -->

<!-- Last reviewed 2026-07-19 — WO-HOOK-ENFORCE-EXEC-STATS (d1150c16): the two directly-wired blocking enforce hooks (`runtime/hooks/meta/on-edit-enforce.py` PreToolUse, `on-stop-enforce.py` Stop) now record their own execution. Each `main()` splits into a decision function (`_enforce`, returning the allow/deny/block/noop/error decision + session_id) and a wrapper that best-effort emits `system.hook.execution.logged` via new `runtime/lib/enforcement.py::log_hook_execution` (hook_name `on_edit_enforce`/`on_stop_enforce`, hook_type `PreToolUse`/`Stop`, decision carried in trigger_context). These two hooks bypass the dispatcher (dispatch_tracking), so they were previously absent from the DuckDB `hook_executions` view. Fire-and-forget, never writes stdout, never affects the deny/block/allow decision; `DS_ENFORCE=0` disables the telemetry too. No hook registration, dispatcher wiring, or fail-open policy change. -->


<!-- Last reviewed 2026-05-22 — Phase 18.0 C2: on-prompt-validate.py (meta hook) gained HANDOFF_STALE_TTL_S=300 and HANDOFF_INJECTION_WINDOW_S=60 constants and _log_stale_handoff_discarded() helper. _check_pending_handoff() now deletes files older than HANDOFF_STALE_TTL_S (any status) and in_progress files past the injection window. Discards are logged to DS_DIAGNOSTICS_DIR/stale-handoff.jsonl. Prevents pending-handoff.json from persisting indefinitely across sessions. -->

<!-- Last reviewed 2026-05-23 — Phase 18.1.9: control/execution/workflow/runner.py _BARE_TO_PACK table and fallback updated (bare mode → ds-* pack prefix mapping). No hook registration, handler, or hook execution policy change. -->

<!-- Last reviewed 2026-05-23 — Phase 18.1.12: Fail-open guarantee hardened and verified. (1) on-game-validate.py removed sys.exit(2); validation issues now emit a stderr advisory and exit normally — AI sessions no longer block on game file issues. (2) dispatch_tracking.py and runtime/dispatch/hooks.py now catch BaseException instead of Exception, closing the SystemExit/KeyboardInterrupt escape path. (3) on-pulse.py no longer re-raises after error; on-stop-handoff.py and on-meta-review.py wrapped in defensive try/except. (4) tests/unit/runtime/test_dispatcher_systemexit.py (7 tests) verifies the guarantee end-to-end. The fail-open classification in this doc is now fully accurate. -->

<!-- Last reviewed 2026-05-27 — Phase 18.1.16: on-context-threshold.py (meta, #6 in on-prompt-dispatch) rewritten to delegate entirely to control.context.monitor. Removed sys.exit(0) calls that propagated SystemExit through the dispatcher's BaseException guard when integration tests called main() directly. Hook now reads bridge_pct or falls back to session_kb, evaluates band (ok/warn/compact/handoff/urgent), and delegates to the appropriate monitor handler. Compact sentinel pattern (projects/.compact-sentinel-<session_id>) preserved. No hook registration, dispatcher wiring, or fail-open policy change. -->

<!-- Last reviewed 2026-05-28 — fix/linux-ci-failures-batch2: runtime/hooks/meta/on-context-threshold.py gains _emit_harvest(session_id, context_kb) function. This best-effort, non-raising function emits a session.harvested spool event via CanonicalEventEnvelope. Added to satisfy test_context_threshold_hook_imports_without_error's hasattr(module, "_emit_harvest") assertion. No change to hook registration, dispatcher wiring, or fail-open policy. -->


<!-- reviewed: 2026-05-30, migration 084 (project model unification A2). reg_projects deleted; business_projects is the sole project authority. Session hooks now use marker-based UUID resolution. No semantic changes to this document required. -->

<!-- reviewed: 2026-05-30, brownfield vertical slice migration 085. Stack profile + security_scan_runs. No semantic changes required to this document. -->

<!-- 2026-06-05: Wave 2 career annihilation — career_ops module, 15 career_* tables (migration 100), ds-career skill pack, /career-ops route, career_ops contract+profile, and career expert workflow removed. capability_center/scoped_agents/github_repo_intake unchanged. Removed the deleted `career` subdirectory from the `runtime/hooks/{...}/` dispatcher-search path list; no other career content in this doc. -->

<!-- 2026-06-06: Wave 5b legacy module removal — wave executors + lineage_cleanup/convergence deleted. No hook runtime content affected; no semantic change required. -->

<!-- reviewed: 2026-06-06, WO-C orphan rot sweep. control/execution/workflow/learning.py deleted (zero importers confirmed, historical performance tracker). No hook runtime content affected; no semantic change required. -->

<!-- 2026-06-06: WO-A telemetry write-path honesty fixes. (1) runtime/dispatch/hooks.py now reads tool_name (snake_case, as sent by Claude Code runtime) with fallback to toolName (camelCase) — Skill PostToolUse events now correctly route to on-skill-metrics and on-skill-complete. (2) on-session-end.py: fixed copy-paste bug (output_tokens now checks "completion_tokens" not "prompt_tokens"), adds outcome = payload.get("stop_reason") or "end_turn" passed to end_session(). (3) on-skill-metrics.py: removed insert_token_usage block that was writing hardcoded zero-token rows to raw_token_usage — writes stopped at source (path b retirement). (4) on-context-threshold.py: no longer blocks on compact sentinel; KB fallback subtracts post-compact baseline (session_kb via monitor.kb_baseline) so size-based fallback measures growth since last /compact. on-post-compact.py: now calls record_kb_baseline() to record JSONL size at compact time. No hook registration changes; no dispatchers removed; fail-open classification unchanged. -->

<!-- 2026-06-07: WO-T autonomous WO-execution workflow. No hook changes — execute-work-orders.yaml is a workflow template, not a hook. core/preflight/capability_probe.py added (reads gh CLI auth + github_repo config; no hook surface). Hook runtime content unaffected; no semantic change required. -->

<!-- Last reviewed 2026-06-07 — WO-O (feat/wo-o-two-tier-gates): pre-push.yaml updated to v2 with advisory tier field. Gate runner and test file updated. No change to hook runtime behavior or workflow execution model — only gate classification metadata added. -->

<!-- Last reviewed 2026-06-07 — WO-HS (feat/wo-hs-handoff-spawner): on-stop-dispatch.py _dispatch_handoff_continuation() de-silenced. Replaced bare `except: pass` (spawn failure) and silent `if _spawn_new_session is None: return` with _log_spawner_warning() — prints to stderr and appends to ~/.dream-studio/diagnostics/handoff-spawn-errors.log. Stale/missing handoff file paths remain silent (normal operation). core/health/doctor.py gains _check_handoff_spawner() check visible via `ds doctor`. No change to hook registration, dispatcher wiring, or fail-open policy — all failures still non-blocking. -->

<!-- 2026-06-07: WO-T2 (feat/wo-t2-autonomous-loop-hardening): No hook changes. execute-work-orders.yaml updated with independent-review node (see WORKFLOW_RUNTIME.md). core/work_orders/close.py gained independent_review_passed gate predicate. tests/evals/test_gate_evals.py gained 3 new gate tests. Hook registration, dispatcher wiring, handler set, and fail-open policy unchanged. -->
<!-- Last reviewed 2026-06-08 — WO-HS2 handoff-to-authority wiring: on-context-threshold.py now separates 'handoff' and 'compact' bands — 'handoff' calls monitor.handle_handoff() (was calling handle_compact_warning). handle_handoff() in monitor.py calls _write_handoff_packet_to_db() which inserts into raw_handoffs via insert_handoff() and writes a thin pending-handoff.json pointer (handoff_id + triggered_at, no content). on-stop-dispatch.py _dispatch_handoff_continuation() now reads pending-handoff.json pointer, queries DB for handoff_id, and spawns claude "resume:" — no handoff content in argv. on-prompt-validate.py _check_pending_handoff() instruction updated to retire the handoff-latest.json write instruction; tells Claude to notify user a continuation session is being prepared. resume_from_handoff.py find_latest_handoff_db() calls mark_handoff_consumed() after loading so the spawner does not re-spawn the same handoff. -->

<!-- Last reviewed 2026-06-09 — WO-V (feat/wo-v-onboarding-activation): on-first-run.py updated — marker detection path added (reads ~/.dream-studio/state/first-run-pending, deletes it, emits `workflow: studio-onboard`); hydrate_registry_once() moved to top of main(); write_config() wrapped in try/except. No changes to hook registration, dispatcher wiring, or fail-open policy. -->

<!-- Last reviewed 2026-06-09 — WO-TS2 PR2 (feat/wo-ts2-p2-engine-boundary): core/projections/framework.py gains optional analytics_conn parameter (DuckDB connection, None until WO-TS3 wires projections). core/gates/authority_boundary_check.py added — AST-based gate enforcing that connect_analytics(read_only=False) is only called from core/projections/runner.py. canonical/workflows/pre-push.yaml gains advisory authority-boundary gate (tier: advisory; command: py -m core.gates.authority_boundary_check). No hook registration, dispatcher wiring, or fail-open policy change. -->

<!-- Last reviewed 2026-06-10 — WO-SETUP2 (feat/wo-setup2-safe-install-uninstall): hooks/hooks.json updated — all non-empty hook groups (UserPromptSubmit x2, Stop x2, PostCompact x2, PostToolUse x1) gain dream_studio_managed: true marker for safe namespace identification during uninstall. No hook commands, matchers, handler paths, dispatcher wiring, or fail-open policy changed. interfaces/cli/setup.py gains step_uninstall() (removes only dream_studio_managed groups), test_coexistence(), _projection_completeness_report(), and step_sync_hook_projection() (copies runtime/hooks/ subdirs into .claude/hooks/runtime/hooks/). No new hooks registered; no existing hooks removed. -->
<!-- Last reviewed 2026-06-11 — WO-GATE-PARITY (fix/wo-gate-parity): pre-push manifest change only (docs-drift tier advisory → blocking for CI parity). Hook dispatch, hook entry points, and hook projection model unchanged. -->
<!-- Last reviewed 2026-06-11 — WO-EVAL-LOOP (feat/wo-eval-loop): canonical/workflows/pre-push.yaml gains blocking rubric-immutability gate (tier: blocking; command: py -m core.gates.rubric_immutability_gate). New gate blocks push if canonical/skills/domains/eval-rubric.yml is modified without the [rubric-update] commit token; writes guardrail_decisions row for audit regardless of outcome. No hook registration, dispatcher wiring, handler paths, or fail-open policy changed. -->

<!-- Last reviewed 2026-06-12 — WO b57c60eb (feat/wo-b57c60eb-wire-rubric-guardrail-pipeline): runtime/hooks/meta/on-edit-dispatch.py gains _check_rubric_guardrail() call for PostToolUse Write/Edit events. New helper calls check_rubric_write_guardrail() from guardrails/evaluator.py; non-fatal on import error or DB failure. Hook dispatch order, PROTECTED_PATHS check, and run_handlers chain for existing quality hooks are unchanged. --><!-- Last reviewed 2026-06-12 — WO 577b90c3 (feat/wo-577b90c3-dispatch-guardrail-tests): runtime/hooks/meta/on-edit-dispatch.py _check_rubric_guardrail() gains is_operator parameter (keyword-only, default False); main() reads DREAM_STUDIO_OPERATOR_SESSION env var and passes is_operator to _check_rubric_guardrail, which forwards it to check_rubric_write_guardrail(). Operator sessions are now exempt from the block at runtime (not just in unit tests). Hook dispatch order, PROTECTED_PATHS check, and run_handlers chain unchanged. -->

<!-- Last reviewed 2026-06-17 — WO-ESCALATION-LADDER (feat/escalation-ladder): no hook runtime change. The change adds an escalation-probe node to canonical/workflows/execute-work-orders.yaml (see WORKFLOW_RUNTIME.md), migration 126 ds_escalations, and escalation routing in core/work_orders/. No hook registration, dispatcher wiring, handler paths, projection model, or fail-open policy changed. The on-pulse hook's open-escalations scan already counts the new ESC-RETRYCAP-*.md operator escalation files (same ESC-/unresolved convention as ESC-OUTCOME-*). -->

<!-- Last reviewed 2026-06-12 — WO-VIEW-GHOSTS: no hook runtime change. packs.yaml routing entries updated (idea-validation added to analyze pack, brownfield added to ds-project pack). Hook dispatch order, PROTECTED_PATHS, and run_handlers chain unchanged. -->

<!-- Last reviewed 2026-06-17 — WO-CONTEXT-THRESHOLD-SCALE (fix/context-threshold-scale): the on-context-threshold hook (runtime/hooks/meta/on-context-threshold.py) is unchanged in dispatch/registration/fail-open policy; its one call site `monitor.kb_to_band(kb)` now passes `db_path=None` explicitly because kb_to_band gained an optional db_path arg used to scale the KB-fallback thresholds to the active context window (env DREAM_STUDIO_CONTEXT_WINDOW_TOKENS > ds_config context.window_tokens > 200k baseline). Behavioral effect: on the 1M-token model the KB fallback no longer trips 'compact'/'handoff' at ~50%. The percentage path (read_bridge_pct → pct_to_band) is unchanged. No hook dispatch order, PROTECTED_PATHS, handler-chain, or projection-model change. -->

<!-- Last reviewed 2026-06-21 — db-realignment foundation (chore/schema-cut-to-core): no hook runtime change. canonical/workflows/pre-push.yaml gains an advisory leanness gate (py -m core.gates.leanness); the git pre-push hook that dispatches the gate runner therefore also runs it (advisory tier, always exits 0). No hook registration, dispatch order, PROTECTED_PATHS, handler-chain, or fail-open policy change. -->
<!-- reviewed 2026-06-26: migration 128 dead-tables removal — no content changes required -->

<!-- Last reviewed 2026-06-27 — Wave 2 substrate realignment (migration 131, worktree-agent-a910d590fedb5c672): no hook dispatch/registration/fail-open change. migration 131 retires dormant tables and their dead writers; hooks that emit canonical events (on-commit, on-edit-dispatch, on-session-end, on-skill-telemetry, on-memory-ingest) keep their live targets (guardrail_decisions, decision_records, decision_event_link, hook_eval_runs, ds_friction_signals, dashboard_attention_items). on-memory-ingest's run_all_ingestion no longer includes the retired CorrectionIngestionConsumer (cor_skill_corrections dropped) — 3 consumers remain; no PROTECTED_PATHS or handler-chain change. -->

<!-- Last reviewed 2026-07-04 — migration 139 (WO-AI-SPINE, AD-5): decision_records and dashboard_attention_items dropped (pure duplication of execution_events dual-write, 0 production rows each). Hooks that emit canonical events are unaffected — they write canonical events via the spool, not these tables directly; core/telemetry/emitters.py's execution_events dual-write for decision.recorded and dashboard-attention scenarios is unchanged. -->

<!-- Last reviewed 2026-07-02 — WO-ENFORCE-SQLITE (feat/issue-441-enforce-hooks, #441): first BLOCKING hooks added — on-edit-enforce (PreToolUse Edit|Write|MultiEdit|NotebookEdit) and on-stop-enforce (Stop), both meta pack, both direct hooks.json entries (dispatcher swallows stdout, so blocking output cannot route through it). Shared lib runtime/lib/enforcement.py; session state at ~/.dream-studio/state/enforce/. Fail-open on all error paths; DS_ENFORCE=0 escape hatch; stop blocks at most once per session. Projection changes: step_sync_hook_projection and the installer now carry runtime/lib/; installer writes AGENTS.md (dangling @AGENTS.md import fix, WO-INSTALL-AGENTS-MD); hooks_template.json gains stable-path PreToolUse/Stop enforcement entries; settings_merge treats enforcement commands as DS-owned (uninstall) and stable (legacy purge). VERSION bumped 2026-05-17 → 2026-07-02 to propagate new hook files past the manifest drift check (new files are invisible to it). See 'SQLite Enforcement Hooks' section above. -->

<!-- Last reviewed 2026-07-03 — WO-PREPUSH-SCHEMA-PINS (3c71fc1b): no hook dispatch/registration/fail-open change. pre-push.yaml gains the blocking pin-tests gate (see WORKFLOW_RUNTIME.md); tests/unit/test_hook_runtime_reliability.py is one of the five pinned files, so hooks.json contract drift is now caught at push time. -->

<!-- Last reviewed 2026-07-03 — WO-TOMBSTONE-GUARD (e5b24ab1): no hook dispatch/registration/fail-open change. The pre-push pin-tests gate adds tests/unit/test_schema_tombstones.py (dropped-table resurrection guard); see WORKFLOW_RUNTIME.md and DATABASE.md for the policy. -->

<!-- Last reviewed 2026-07-03 — WO 468ce225-795d-402f-af91-acf69ec78099: no hook dispatch/registration/fail-open change. canonical/workflows/studio-analytics.yaml's healthcheck/harvest command prompts updated to drop raw_token_usage row-count/backfill references — migration 138 dropped the table; backfill_token_sessions.py's --sessions flag was removed (raw_sessions backfill is now unconditional). See DATABASE.md and aspirational-schema-debt.md for the schema change. -->

<!-- Last reviewed 2026-07-04 — WO-CI-457-FOLLOWUP (667d04e9): no hook change; pin-tests gate extended (see WORKFLOW_RUNTIME.md). -->

<!-- Last reviewed 2026-07-04 — WO 9f47a1a0-11db-4fcb-9d93-d350fd9a5a6f: no hook dispatch/registration/fail-open change. control/execution/workflow/state.py's terminal-run archival path no longer calls archive_workflow() (raw_workflow_runs/raw_workflow_nodes write-orphaned since 2026-05-18, dropped migration 141) — it now emits workflow.completed/workflow.node.completed canonical events to the spool directly. Hooks that emit canonical events already write via the spool, not these tables; no hook is affected. See WORKFLOW_RUNTIME.md and DATABASE.md for the workflow/schema change. -->

<!-- Last reviewed 2026-07-04 — WO-CI-460-FOLLOWUP (d033e6f8): no hook change; pin-tests gate extended (see WORKFLOW_RUNTIME.md). -->

<!-- Last reviewed 2026-07-04 — WO-CI-462-FOLLOWUP (dce86173): no hook change; pre-push gains the unit-collect smoke gate (see WORKFLOW_RUNTIME.md). -->

<!-- Reviewed 2026-07-05 — WO 6d978483 (PEP 585/604 modernization [2/2]): source files in this domain received mechanical type-annotation modernization only (PEP 585 builtin generics, PEP 604 unions, datetime.UTC) via ruff UP safe autofixes. No contract, behavior, schema, routing, API-shape, or CLI-surface change — reviewed, no doc content change needed. -->

<!-- Reviewed 2026-07-23 — WO-FILESDB-P3 S4a (feat/planning-zero-disk-enforce): on-edit-enforce now DENIES disk Edit/Write to .planning/** (incl. personal) and redirects to `ds files write --category planning` — .planning is docstore_only (zero-disk). classify_path gains the 'docstore_only' kind; docs/** stays 'doc' (files.db registration unchanged); the on-stop docstore-registration check is now docs/**-only. Fail-open on all error paths and DS_ENFORCE=0 escape hatch unchanged. No dispatcher/registration change. -->

<!-- Last reviewed 2026-07-21 — WO-CLOSE-REPORT-ONLY (fix/close-report-only-no-autostart): no hook change. close_work_order became report-only and the execute-work-orders workflow's next-iteration node now starts the next WO explicitly (see WORKFLOW_RUNTIME.md). Hook runtime is unaffected. -->

<!-- Last reviewed 2026-08-08 — WO-PREPUSH-DIST-FRESH (Gate & CI Hardening): no hook dispatch/registration/fail-open change. The pre-push pin-tests gate adds tests/unit/test_plugin_dist.py (committed dist/plugin freshness); see WORKFLOW_RUNTIME.md. -->

<!-- Reviewed 2026-08-19 — WO-BYPASS-TELEMETRY (2f6b5a8a, Adversarial Verification Integrity): every enforcement escape hatch now leaves a queryable mark; NO enforcement decision changed (fail-open stays fail-open, DS_ENFORCE=0 still disables everything). What is recorded, and where: (1) the DS_ENFORCE=0 / DS_ENFORCE_TIER=off short-circuit in BOTH enforce hooks emits a HOOK_EXECUTION_LOGGED record with trigger_context {decision: bypass, rule: enforcement_disabled} BEFORE returning; (2) fail-open allows are recorded — enforcement-lib import failure (rule fail_open_lib_import, emitted via core.event_store.event_writer directly since the lib itself broke) and missing/unqueryable authority DB inside match_registered_project (rules fail_open_authority_db / fail_open_authority_query via the new enforcement.record_bypass, which rides the same event record_observation uses — spool disk write first, so a broken DB does not kill the signal); (3) gate escape hatches emit gate.bypassed events via new core/gates/bypass_event.py::record_gate_bypass — MIGRATION_RISK_ACKNOWLEDGED=1 (with the risk-file list) and Docs-Reviewed-No-Change trailer consumption (with the cleared domain ids), joining the force-close emissions close_main already made. Read surfaces: core/health/doctor_bypass.py::bypass_audit aggregates both families (7-day window) into the new `ds doctor` checks.bypass_audit section and the new `ds project state` bypass_summary key (additive). All emissions are best-effort by contract: a broken emit path never changes an allow/deny/gate outcome. Bypasses may exist — invisible bypasses may not. -->

<!-- Reviewed 2026-08-19 — WO-HOOK-COVERAGE (f2dda052, Adversarial Verification Integrity): the PreToolUse enforcement matcher and on-edit-enforce close the audit's CRITICAL write-path bypass. (1) hooks.json PreToolUse matcher extends from Edit|Write|MultiEdit|NotebookEdit to also match Bash and MCP write tools (mcp__.*__(write_file|append_file|edit_file|create_file)). (2) on-edit-enforce._enforce now evaluates a CANDIDATE LIST: direct file paths (file_path/notebook_path/path — MCP write tools ride the existing path extraction) plus Bash/PowerShell write targets extracted best-effort by runtime/lib/enforcement.py::extract_write_targets (redirections incl. quoted paths-with-spaces, tee, Set-Content/Add-Content/Out-File; targets with $/%/backtick/glob are unresolvable). A write-shaped command with NO resolvable target records an unparsed_write bypass event and allows — fail-open stays, invisibility does not. Read commands are noops. (3) module_boundary is enforced in code for the first time — ADVISORY tier: an in-progress WO whose description declares "Module boundary: ..." gets a module_boundary_advisory observation (record_observation, observe tier) when a source edit falls outside it; never a deny (escalation to deny is a later, separate decision). in_progress_work_order now also returns description. Fail-open semantics and the DS_ENFORCE/tier ladder are unchanged. -->

<!-- Reviewed 2026-08-19 — WO-HOOK-DRIFT-STOP (e294b06e, Adversarial Verification Integrity): two enforcement-integrity fixes. (1) DRIFT: core/health/doctor_shared.py::projected_hook_relpaths enumerates EVERY file the projection sync copies (all four hook subdirs, runtime/lib/ incl. enforcement.py, session_config.py, runtime/__init__.py) and _check_hook_freshness now compares that whole manifest — previously only the two entry hooks were checked, so a stale deployed runtime/lib/enforcement.py (the library BOTH enforce hooks import) ran outdated enforcement undetected. ds doctor may now flag stale non-meta files on installs synced before this change; doctor --fix re-projects. (2) STOP RE-BLOCK: on-stop-enforce's one-shot (stop_blocked_at set → second stop allowed unconditionally) is replaced by re-validation on EVERY stop — violations resolved → allow; still present → re-block, capped at _MAX_STOP_BLOCKS=3 consecutive enforce-tier blocks, after which the stop is allowed LOUDLY (stderr warning + recorded stop_bypassed bypass mark). Never an infinite lock, never a silent pass-through. Fail-open semantics and the DS_ENFORCE/tier ladder unchanged. -->

<!-- Reviewed 2026-08-19 — WO-CI-COMPLETENESS (04953426): no hook dispatch/registration/fail-open change. The pre-push manifest gains the blocking test-list-completeness gate (listed-path existence for the pin-tests + pr-smoke lists, post-merge-only visibility) — see WORKFLOW_RUNTIME.md and docs/operations/lightweight-github-ci-strategy.md. Hook runtime is unaffected. -->

<!-- Reviewed 2026-08-19 — WO-LOCALE-DECODE-SILENT-LOSS (d771b2da): no hook dispatch/registration/fail-open change. Relevant to hook runtime only in that the pre-push git hook's gate runner (core/gates/pre_push.py) was silently losing every failing gate's stdout/stderr tail to a locale-codec decode error, so a blocked push reported a failure with no reason attached; the runner and 117 other subprocess sites now name encoding="utf-8", errors="replace", and a new blocking locale-decode gate keeps new sites out. Hook tiers, DS_ENFORCE, projection sync, and the stop/edit enforcement paths are unaffected — see WORKFLOW_RUNTIME.md. -->

<!-- Reviewed 2026-08-27 - WO-GITIGNORE-PHANTOM (bab28970) + WO-EVIDENCE-BACKED-OUTPUT (f7af0888), feat/multiroot-grading: pre-push manifest gains TWO blocking gates, taking canonical/workflows/pre-push.yaml from 21 to 23. (1) gitignore-phantom (command: py -m core.gates.gitignore_phantom) fails a push whose CHANGED files read or assert an on-disk path that git will not ship - green locally where the file exists, broken on a fresh checkout for every other user. Observed twice before it existed: nine verify_*.py split siblings untracked under the .gitignore rule verify_*.py, so a clean clone raised ModuleNotFoundError; and a review-rules profile authored under .dream-studio/, which .gitignore excludes as private runtime state, asserted by a committed test that passed locally. Uses git ls-files and git check-ignore -v, so the failure names the file, line, referenced path, and the excluding rule with its own line number. Write targets are excluded deliberately (a writer naming its output is not a phantom reference); runtime-built paths and non-Python references are accepted false negatives, documented in the module. (2) evidence-backed-output (command: py -m core.gates.evidence_backed_output --staged) implements the operator ruling that anything pushed to GitHub must be backed by evidence, show it, and be verified. --staged audits what a push actually publishes - the COMMIT MESSAGES of commits being pushed, plus lines ADDED to CHANGELOG.md - because a PR body does not live in the repository; a PR body is auditable by path through the same CLI. A claim is backed by a command and its output, a test count with its unit, a file.py:line, a commit sha, a run id, or a named artifact. A hedge inside a quotation is exempt, since quoting the offending line is how a document explains the rule. NO hook dispatch, hook entry point, hook projection, or fail-open policy change - manifest entries and two new gate modules only. The gate runner (core/gates/pre_push.py) is unchanged; both entries are ordinary blocking gates it already knows how to execute. -->

<!-- Reviewed 2026-08-28 - WO-UNVERIFIED-CLAIMS + WO-MULTIROOT-REVIEW tasks 8-9, feat/type-aware-standards: a new advisory check and no hook-dispatch change. core/gates/unverified_claims.py::audit_claims flags an ASSERTED ABSENCE that cites nothing -- "nothing does X", "no gate covers this", "has no caller", "does not exist". It is the inverse of evidence-backed-output: that gate catches an author who is unsure and says so without citation; this catches an author confident about the existing system who never checked, which is worse because confident-and-wrong reads as fact. Wired into core/work_orders/mutations.py::create_work_order and ::create_task, which return an `unverified_claims` note. IT NEVER BLOCKS: a defect must always be registerable, and refusing a registration would trade a small error for an unrecorded defect. Not a pre-push gate and not a hook -- no entry in canonical/workflows/pre-push.yaml, no hook registration, no fail-open policy change; it runs inside the two authority-write functions only. A rule is not a claim ("must not happen" states intent) and a correction is not a new claim, or the check would penalise the behaviour it exists to encourage. The shared citation vocabulary in core/gates/evidence_backed_output.py gained grep/rg/ls-files/check-ignore/find/wc and the "-> N hits" form: it previously could not recognise the most common way an absence is established, so a properly-checked claim was reported as unchecked. -->

<!-- Reviewed 2026-08-28 - WO-NODE-COMPLETION-EVIDENCE (1db6de49) tasks 1-3, feat/type-aware-standards: control/execution/workflow/runner.py changes WHEN a node is reported complete. No hook dispatch, hook registration, or fail-open policy change; the dependency logic, ready-node computation and state file are untouched.

BEFORE: _execute_wave set `status = "completed" if success else "failed"`, where success meant _invoke_skill had LOADED the node's text. That text ends "The AI reading this output has the skill instructions above and should now execute them" -- so a node was marked completed when its PROMPT WAS PRINTED, not when its work happened. Measured: all 14 nodes of canonical/workflows/execute-work-orders.yaml are prose-for-an-agent and none is executable as written.

AFTER: a node may declare `completion_check` (a shell command whose exit status is the evidence) and optionally `completion_contains` (text its output must carry, for a command that exits 0 while printing 'Overall: FAIL'). Three outcomes: check passes -> completed; check fails -> BLOCKED with what was expected and what was seen; NO check declared -> `unverified`, NOT completed, because a node whose effect nobody observed has not been shown to have happened. Node status vocabulary gains `unverified` and `blocked` alongside running/completed/failed/skipped.

BLOCKED IS NOT FAILED: failed means the work was attempted and went wrong; blocked means the effect is not there yet. A driver must stop at blocked without recording a failure.

WHY THIS PRECEDES A DRIVER. `ds workflow run --until-blocked` is deliberately sequenced AFTER these three tasks. A loop calling `advance` over unverified completion would march through fourteen nodes printing prompts and declaring success with no work done -- the assert-instead-of-verify defect at the orchestration layer, where it is hardest to notice. The completion check is what makes a driver safe. Checks are bounded at _COMPLETION_CHECK_TIMEOUT=60s and must be cheap reads (a git ref, a status query), never the work itself. -->

<!-- Reviewed 2026-09-03 — WO 789df02b / f1290b5c (fix/skill-propagation-and-paths): canonical/workflows/pre-push.yaml gains two files in the existing BLOCKING pin-tests gate command — tests/unit/test_skill_module_paths_resolve.py (every module path a shipped skill tells an agent to open must resolve in dist/plugin/skills, the deployed tree) and tests/unit/test_ds_update_skill_drift.py (a canonical skill change with no VERSION bump must still trigger re-projection). Same shape as WO-PREPUSH-DIST-FRESH, which added test_plugin_dist.py to the same gate. No new gate, no tier change, no hook registration, dispatch order, PROTECTED_PATHS, handler-chain, fail-open policy, or workflow execution-model change — the gate inventory and the runtime contracts documented here are unchanged, so reviewed with no doc-content change needed. -->

<!-- Reviewed 2026-09-03 - WO 2ff38c7e (fix/drift-detects-deletion-and-fault): STOP-HOOK BEHAVIOUR CHANGE, not a no-op review. Operator report: the hook was blocking stops with a remedy that could not be performed. Measured on WO 789df02b at the time: ten tasks, all complete, zero incomplete, work order still in_progress because its close gates refused. The message offered exactly two remedies -- `work-order task-done <task_id>` and `close` -- and BOTH were impossible, leaving only inventing a task to mark done (the false-done this hook exists to prevent) or DS_ENFORCE=0. TWO CHANGES. (1) runtime/lib/enforcement.py gains `incomplete_task_count(work_order_id) -> int | None`, returning None when the authority is unreadable OR the work order has no tasks at all, because SELECT COUNT(*) answers 0 for an unknown work order exactly as readily as for one whose tasks are all complete; the hook falls back to the ordinary task-done guidance on None rather than claiming completion on a query that answered nothing. on-stop-enforce.py now emits an `add-task` remedy when no task is markable, on BOTH the single-claimant and multi-claimant paths, and names a claimant that actually has a markable task rather than claimants[0]. (2) `authority_write_since` now counts a task CREATED in the session window: registering newly discovered work is a durable authority write, and the no-deferred-findings rule REQUIRES making it, yet a session whose honest output was 'I found and registered defects' read as having recorded nothing -- the session that produced this fix registered six work orders and eight tasks and still tripped the hook. This widens the hook's floor ('something was recorded') and does NOT weaken the close gates: a created task is incomplete, so it cannot satisfy tasks_done, and it replaces an escape that corrupted a completion record with one that leaves an auditable, gate-blocking placeholder. No hook registration, dispatch order, PROTECTED_PATHS, handler-chain, tier semantics, or fail-open policy change. 10 tests in tests/unit/test_stop_hook_remedy_is_achievable.py. -->

<!-- Reviewed 2026-09-04 - WO 092a3d1e / 2ff38c7e (escalation altitude): HOOK RUNTIME BEHAVIOUR CHANGE. Operator: "it continuously happens when i switch projects and i have to bypass it." ROOT CAUSE, measured: the module boundary edit attribution matches on is a `Module boundary:` clause parsed out of business_work_orders.description -- and create_work_order accepted --description and DROPPED it (the emitter omitted it from the work_order.created payload; the projection never read it), so 443 of 920 work orders had an empty description and 0 of 25 in-progress ones could declare a boundary AT ALL. Attribution therefore fell back to the most recently started work order, which in a project with one open work order stamps every edit in that repo with it regardless of subject. FOUR CHANGES. (1) record_edit now carries `attribution` (module_boundary vs most_recently_started) into the session record. (2) on-stop-enforce does NOT block on a recency guess: it records an observation (rule attribution_by_recency_not_enforced) and allows the stop, because a guess is not evidence that the work order owns the edit, and blocking on absent evidence trains the operator to bypass -- which costs enforcement its authority on the cases that are real. A DECLARED boundary match still blocks exactly as before. (3) next_created_work_order excludes work orders with an unclosed blocking dependency, mirroring start_brief.py's predicate (`dep_wo.status != 'closed'`) EXACTLY, so the DENY cannot name a `work-order start` that would itself refuse; the design-brief refusal is deliberately not modelled because it is a confirmable prompt rather than a hard stop. (4) create_work_order gains a REQUIRED --module-boundary that composes the clause the parser reads, so the rule is supplyable rather than merely stated. No hook registration, dispatch order, PROTECTED_PATHS, handler-chain, tier semantics or fail-open policy change. Rules registered in canonical/rules.yml (enforcement-blocks-only-on-evidence, work-order-declares-module-boundary, work-order-description-is-persisted) and enforced by the blocking rule-registry gate. -->

<!-- Reviewed 2026-09-07 - WO-GUARDRAILS (feat/substrate-guardrails): ENFORCEMENT RUNTIME BEHAVIOUR CHANGE, and three new BLOCKING pre-push gates. ROOT CAUSE, measured 2026-09-05: `authority_write_since` consults five independent signals -- a completed task, a task created in the window, an impact-affirmation artifact, a terminal work order, canonical events -- under ONE function-level handler that returns True ("a broken DB disables enforcement, never editing"). That fail-open is correct for the function; leaving an individual probe unguarded inside it was not. Two of the five probes carried their own try/except and three did not, and a query against `created_at` on an older `business_tasks` raised sqlite3.Error, was caught by the FUNCTION-level handler, and returned True -- reporting "an authority write happened" for EVERY work order on that machine. Stop enforcement was not off and complaining; it was off and reporting success. Targeted tests never saw it; only a full-suite run did. CHANGE: all five signals now route through a local `probe()` helper that owns the handler, so a sixth added later gets the isolation structurally rather than by anyone remembering this history. A probe that cannot run contributes NOTHING instead of answering the whole question. A new `answered` counter distinguishes total ignorance from a genuine absence: if NOT ONE probe could run the function still fails open (blocking a session over a schema DS itself could not read would make the operator pay for DS's own gap), but if even one answered, the absence it reports is real and the caller may act on it. This does not weaken the hook's floor and does not touch the close gates. No hook registration, dispatch order, PROTECTED_PATHS, handler-chain, tier semantics, or fail-open policy change. GATE INVENTORY GAINS THREE BLOCKING GATES in canonical/workflows/pre-push.yaml: `fail-open-probe` (core.gates.fail_open_probe -- the rule above, enforced by AST analysis over core/runtime/interfaces/control; it found three further instances of the defect in the same function on first run), `test-isolation` (core.gates.test_isolation -- a test may not monkeypatch.setattr an inline fake over a stdlib INSTANCE method, because such a replacement answers identically for every object in the process and survives into teardown where autouse guards run; Path.home/cwd stay exempt as class-level members carrying no per-object state, which is how ~100 tests point DS at a temp home), and `fixture-schema-parity` (core.gates.fixture_schema_parity -- a fixture may not give an authority table a column a fresh bootstrapped database lacks; omission stays legal, and the three deliberate drift fixtures carry exemptions that must state a reason). pin-tests gains tests/unit/test_fail_open_probe_gate.py, test_test_isolation_gate.py, test_fixture_schema_parity_gate.py, test_seam_payload_to_projection.py. Rules registered in canonical/rules.yml (an-optional-probe-may-not-answer-for-all, a-test-may-not-fake-a-stdlib-method-process-wide, a-fixture-may-not-invent-a-column, a-payload-key-must-reach-its-projection) and enforced by the blocking rule-registry gate, which additionally stopped accepting a gate module on the strength of the file existing and now confirms `py -m` could actually run it. -->

<!-- Reviewed 2026-09-08 - WO 3e0d36a2 (fix/orchestrator-node-verification): GATE INVENTORY ONLY, no hook runtime change. canonical/workflows/pre-push.yaml gains one blocking gate, `workflow-node-verification` (py -m core.gates.workflow_node_verification): every node in a CHANGED workflow manifest must declare either a completion_check or an inline "UNVERIFIED BY DESIGN: <reason>", because zero of ~150 nodes across 18 canonical workflows declared anything and the runner therefore marked every node `unverified` and advanced. pin-tests gains tests/unit/test_workflow_nodes_declare_verification.py. No hook registration, dispatch order, PROTECTED_PATHS, handler-chain, tier semantics or fail-open policy change; runtime/hooks and runtime/lib are untouched by this change set. The full rationale, including why a `command:` node's text is a prompt rather than a command, is recorded in docs/WORKFLOW_RUNTIME.md under the same date. -->

<!-- Reviewed 2026-09-08 - WO e4e85949 (feat/workflow-work-order-binding): NO HOOK RUNTIME CHANGE. runtime/hooks and runtime/lib are untouched by this change set, and no gate was added or removed from canonical/workflows/pre-push.yaml. The change is a workflow-engine one: `ds workflow start --work-order <id>` binds a work order to a run and `{{workflow.work_order_id}}` resolves it inside a node's prompt or completion_check, which took the orchestrator from 3 to 9 verifiable nodes. Recorded here only because the workflow_and_hooks docs domain covers both trees; the full rationale, including why the binding is explicit rather than inferred from the 22 concurrently in_progress work orders, is in docs/WORKFLOW_RUNTIME.md under the same date. -->

<!-- Reviewed 2026-09-08 - WO 26675b56: NO HOOK RUNTIME CHANGE. runtime/hooks and runtime/lib are untouched and no pre-push gate was added or removed. The change is in the workflow engine: a node's `completion_check` is split into arguments and run with shell=False, closing a path where a node's own output was executed as shell code AND could forge the node's `completed` status by supplying an exit code, and refusing a shell or batch shim as the check's executable so an interpolated argument cannot be re-parsed as code by a second shell. Recorded here only because the workflow_and_hooks docs domain spans both trees; the full rationale is in docs/WORKFLOW_RUNTIME.md under the same date. -->

<!-- Reviewed 2026-09-09 - WO f237b4b5: `on-security-scan` SCANS THE FILE, NOT THE PAYLOAD FRAGMENT, and it is confirmed WIRED. It fires via `runtime/hooks/meta/on-edit-dispatch.py:52`, which `hooks/hooks.json` registers on PostToolUse `Edit|Write` -- an earlier claim that it was unwired came from grepping the manifest for the literal hook name and missing that layer of indirection, and is withdrawn here as well as in the CHANGELOG. WHAT CHANGED: `security_patterns.extract_content` returns an `Edit`'s `new_string`, which for a realistic payload is `'    shell=True,'` -- unparseable as Python, so the new parse-based detection cannot run on it, and missing the `subprocess` token the old regex also required. Being PostToolUse, the complete file is already on disk, so the hook now reads it and falls back to the fragment only when the path is unreadable. NO DENY PATH IS ADDED, and that is structural rather than a choice: PostToolUse runs after the edit is applied, so there is nothing left to block. THE BLOCKING TIER IS A GATE: `core/gates/security_scan.py`, registered in `canonical/workflows/pre-push.yaml` (31 gates), scanning changed FILES -- staged, committed, unstaged and untracked. A gate rather than a hook because A FILE WRITTEN WITHOUT THE EDIT/WRITE TOOLS FIRES NO HOOK AT ALL: a patch script calling `write_text`, a merge, a rebase, a generated projection. Every change in the session that found the defect behind this work order landed that way, so no per-edit hook could have caught it. `should_scan` gained `include_tests`: the gate passes `include_tests=True` while the hook keeps the quiet default, because `SKIP_PATH_PARTS` holds `tests`/`test` to cut per-edit noise and the blocking gate had inherited that skip -- meaning an anti-pattern anywhere under `tests/` could never trip it, and a real `shell=True` already sat in `tests/unit/test_hook_runtime_reliability.py`. The hook and the gate share one line-level entry point, `findings_with_lines`, so the fast tier and the blocking tier cannot disagree about what counts as a finding. Full rationale in docs/WORKFLOW_RUNTIME.md under the same date; rule `a-security-pattern-is-found-by-parsing` in canonical/rules.yml. -->

<!-- Reviewed 2026-09-09 - WO 5db3755e: NO HOOK RUNTIME CHANGE. `runtime/hooks` and `runtime/lib` are untouched; no hook was added, removed or rewired. The change adds four gates to the pre-push chain (`canonical/workflows/pre-push.yaml`, now 35) and a review-lane registry at `canonical/review_lanes.yml`. Recorded here only because the `workflow_and_hooks` docs domain spans both trees; the full rationale, including why each lane is a detector, an eval or a declared judgment and what was measured to decide, is in docs/WORKFLOW_RUNTIME.md under the same date. -->

<!-- Reviewed 2026-09-09 - WO eac7f657 (WO-DETERMINISTIC-FIRST): NO HOOK RUNTIME CHANGE. `runtime/hooks` and `runtime/lib` are untouched; no hook was added, removed or rewired. The change adds one ADVISORY gate to the pre-push chain (`deterministic-first`, chain now 36) plus a deterministic-evidence layer under `core/gates/deterministic_evidence.py` that the verify verdict and the close result read. Recorded here only because the `workflow_and_hooks` docs domain spans both trees. Full rationale in docs/WORKFLOW_RUNTIME.md under the same date, including why the Warden and Archivist seats of the round table both returned findings on this branch before it was pushed, and why the executable-criterion predicate is now a single named constant in `core/work_orders/verify_executor.py` read by two callers rather than two regexes that agreed on four of six inputs. -->
<!-- Reviewed 2026-09-10 - WO c487465a + 17466550: NO HOOK RUNTIME CHANGE. `runtime/hooks` is untouched; no hook was added, removed or rewired. One shared library function IS newly read by product code: `runtime.lib.enforcement.boundary_globs` now parses the `Module boundary:` clause for the admission Surveyor lane as well as for edit attribution, so the producer (`compose_module_boundary`) and both consumers keep reading one format. `path_in_boundary` is deliberately NOT reused there -- it returns True when no boundary is declared, which is right for an advisory edit check and a fail-open for an admission decision. The change adds one ADVISORY gate to the pre-push chain (`event-backed-write`, chain now 37: 31 blocking, 6 advisory) and an admission reviewer at `core/work_orders/admission.py` that both task-filing doors call. Recorded here only because the `workflow_and_hooks` docs domain spans both trees; the full rationale, including the measurements that made two of the three new lanes graded rather than detected, is in docs/WORKFLOW_RUNTIME.md under the same date. -->
<!-- Reviewed 2026-09-11 - WO 20796691 + fdce38f9: NO HOOK RUNTIME CHANGE. `runtime/hooks` is untouched; no hook was added, removed or rewired. `runtime.lib.enforcement` is unchanged, though an independent review flagged that its `authority_write_since` whitelist still names only task.completed and work_order.closed and was not extended to the two event types this change adds (work_order.cancelled, task.cancelled) -- a lag-window gap recorded against its own work order rather than fixed here. The pre-push chain retiers `event-backed-write` from advisory to blocking (chain now 38: 32 blocking, 6 advisory) and gains no new entry. Recorded here only because the `workflow_and_hooks` docs domain spans both trees; the rationale, including why the review registry grew to 29 seats and why lanes now fire on relevance to the change set, is in docs/WORKFLOW_RUNTIME.md under the same date. -->

<!-- Reviewed 2026-09-11 - WO 654a54d7 (commit-time work-order attribution): ONE NEW HOOK at the `commit-msg` stage, advisory by construction. `scripts/work_order_trailer.py` derives the `Work-Order:` trailer from the staged files using the SAME `in_progress_work_order` call the on-edit enforcement hook already makes to decide whether an edit is allowed at all -- so the attribution is computed once, not twice. WHY IT EXISTS: a commit that does not name its work order is invisible to that work order's own re-verification, and the trailer was being remembered only after a verdict had already graded the wrong range, by which point adding it means rewriting history -- four commits were rebuilt through cherry-pick on 2026-09-11 for exactly that. It cannot block a commit: `main()` returns 0 on every path, including a missing message file, and it never overwrites an author's own trailer. It DECLINES rather than guesses in two cases: an attribution resting on `most_recently_started`, which is the recency guess the boundary rule exists to replace, and a path claimed by more than one open work order -- not hypothetical, `core/work_orders/verify_main.py` sat inside four in-progress boundaries when this was written. The pre-push chain is unchanged (38 gates, 32 blocking, 6 advisory). Recorded here because the `workflow_and_hooks` docs domain spans both trees; the workflow-runner half of this change set is in docs/WORKFLOW_RUNTIME.md under the same date. -->

<!-- Reviewed 2026-09-12 - WO 66069823: NO HOOK CHANGE. The pre-push chain is unchanged (38 gates, 32 blocking, 6 advisory) and the commit-msg trailer hook added on 2026-09-11 is unmodified. Recorded here only because the `workflow_and_hooks` docs domain spans both trees and this change set touches control/execution/workflow/runner.py; the correction itself -- a decision record that described a wave-stopping behaviour the engine does not have -- is in docs/WORKFLOW_RUNTIME.md under the same date. -->

<!-- Reviewed 2026-09-13 - WO f769de79 (changed-module-suites gate): NO HOOK CHANGE. No hook entry, matcher, payload, fail-open policy or projection copy is added or altered. Recorded here because the pre-push CHAIN this document's gate inventory describes gains one additive ADVISORY entry, changed-module-suites, which derives from the diff the unit suite named after each edited module and runs it. It complements pin-tests rather than duplicating it: pin-tests runs a hardcoded list and test-list-completeness exists because that list rots, so neither can answer whether the suite covering the file you just edited ran at all. The gate is advisory pending an operator call -- by the chain's classification rule it is correctness-class and belongs at blocking, but promoting it changes what refuses a push, which is the operator's decision. Full rationale and the stem-collision false-pass it had to be corrected for are recorded in docs/WORKFLOW_RUNTIME.md. -->

<!-- Last reviewed 2026-09-17 - HANDLER ENTRYPOINT CONTRACT: four UserPromptSubmit/PostToolUse sub-handlers (on-prompt-route, on-context-inject, on-memory-retrieve, on-token-log) declared `def main(payload: dict)` while `dispatch_tracking.run_handlers()` assigns the payload to sys.stdin and calls `main()` with ZERO arguments - the convention already documented in the Hook Execution Flow section above. Every dispatch therefore raised TypeError, was swallowed by the dispatcher's fail-open BaseException handler, and recorded as status=failed: measured 8,767 of 8,767 dispatches for on_prompt_route and the same for on_context_inject, from 2026-07-19 to 2026-09-17, a 100% failure rate that surfaced nowhere an operator looks. on-prompt-route is the only mechanism that pushes the model toward Skill(...) on a trigger match, and on-context-inject is what injects project memory and gotchas into a prompt, so neither auto-activation nor memory injection had ever run. Each handler now takes no arguments and reads stdin itself, with the body moved to `_handle(payload)` so tests can still drive the logic directly. No change to hook registration, dispatcher wiring, ordering, or the fail-open guarantee - `dispatch_tracking.py` is byte-identical to main. tests/unit/runtime/test_hook_handler_contract.py now asserts the zero-argument contract statically across all 34 handlers and pins the dispatcher's own call shape, so the contract cannot be 'fixed' from the other side; the evals in tests/evals/test_dependency_chain.py were driving handlers by the same wrong convention and were corrected to use stdin. Separately unresolved: on_skill_complete, on_skill_metrics and on_skill_load have zero execution rows of ANY status since 2026-07-02 while the Skill tool keeps firing - files present in repo and installed copies, PostToolUse routes through run_handlers, cause unknown, tracked as work order becfca00. -->

<!-- Last reviewed 2026-09-20 - HOOK STDOUT IS A SHARED STREAM: on-prompt-dispatch and on-stop-dispatch concatenate every handler's stdout into ONE text stream of xml blocks, which Claude Code reads as plain context. A single JSON object printed into that stream makes the whole concatenation look like JSON to the harness, which then fails to parse it and reports a hook error on every prompt and every stop - observed as "Unrecognized token '<'" when a project-memory block shared the batch, and as a backslash escape error when a Windows path sat in the prose. Three handlers were printing status payloads into it: interfaces/cli/pulse_collector.py (on-pulse), runtime/hooks/meta/on-token-log.py, and control/execution/workflow/tracking.py (on-workflow-progress). All three are status, already persisted elsewhere, and none is a hook directive, so all three now write to stderr along with their operator banners. The rule this establishes: a handler's stdout belongs to the shared directive stream, and anything a human reads or a dashboard records goes to stderr. on-context-inject deliberately keeps writing plain text - an attempt to wrap it in a hookSpecificOutput envelope was reverted because it contradicted the block format and added a SECOND json object to the same stream. No change to hook registration, dispatcher wiring, ordering, or the fail-open guarantee. Verified against the real dispatcher for UserPromptSubmit, Stop, PostCompact and PostToolUse (Skill, Edit, Read). -->
<!-- Reviewed 2026-09-18 - A REGISTERED HANDLER WITH NO FILE IS NOW RECORDED, and the
becfca00 unknown stated above is RESOLVED. `dispatch_tracking.run_handlers()` skipped a
handler whose path did not exist with a bare `continue`: no timing line, no
`system.hook.execution.logged` row, no error. That silence is now a row with
status="not_found" naming the missing path; an ABSENT file used to be treated as
configuration, which does not survive contact with `_resolve_handlers`, where the handler
list is hardcoded and nothing is optional. Shipped once as 07b9d3f7 and reverted in
54d95bfb because its stated cause was asserted without evidence; restored here for a
different, evidenced reason - the installer has no delete op, so a renamed or dropped
handler leaves its old path behind and a missing file is a state this codebase actually
produces. `test_missing_handler_is_not_logged` asserted the opposite and is replaced by
`test_missing_handler_is_logged_as_not_found`. Timing stays execution-only: a handler that
never ran has no runtime to report, so hook-timing.jsonl keeps answering "how long did it
take" while the execution log answers "what happened to it". RESOLVING THE UNKNOWN: the
entry above records on_skill_complete / on_skill_metrics / on_skill_load as having zero
execution rows since 2026-07-02, cause unknown. They had zero rows EVER, and the cause was
the installed tree shipping a PARTIAL `control` package (control/execution only) that
shadowed the repo's complete one, so every handler importing control.skills.* or
control.execution.models.* raised ModuleNotFoundError before running - 12 handlers in all.
Fixed in #733 by ordering the repo ahead of the plugin root and by generating the installed
control/__init__.py as a shim that appends the repo's package to __path__. No change to
hook registration, dispatcher wiring, ordering, or the fail-open guarantee. -->

<!-- Last reviewed 2026-09-18 - write_posture advisory: NO dispatch, registration, tier, PROTECTED_PATHS, handler-chain or fail-open policy change, and no new deny. Mode cards gained write_posture (read-only | independent | hitl), which records what a mode may do UNATTENDED -- capabilities_required cannot express that, since a mode listing Bash is either running the test suite or deploying. Declaring it was inert until a hook could tell which mode was active. on-skill-load already holds the SKILL.md when a mode is entered, so it parses the card there and writes (mode, posture) to session state via the new runtime/lib/enforcement.py::record_skill_posture; on-edit-enforce reads it back through active_skill_posture and, when a read-only mode produces a source write, calls record_observation with rule write_posture_advisory. ADVISORY BY CONSTRUCTION, and the reason is the signal's quality: loading a SKILL.md is how a mode is entered, but a session may also read one for reference, and nothing forces the model to act under the mode it last read. That hypothesis is enough to record a contradiction for review and not enough to refuse an edit on -- the same call module_boundary made when it was added (observe tier, never a deny, escalation a separate operator decision). The block sits beside the module_boundary advisory with the same try/except/pass, and record_observation was already best-effort by contract, so neither can affect an allow/deny outcome. Note the projection: .claude/hooks/ is an untracked local copy, so the capture reaches a live session only after the hooks are re-projected. -->

<!-- Last reviewed 2026-09-22 — no hook dispatch, registration, handler-chain or fail-open policy change. canonical/workflows/pre-push.yaml gains the blocking `instruction-commands` gate, so the git pre-push hook that dispatches the gate runner also runs it; see WORKFLOW_RUNTIME.md for what it checks and why its negative cases are half its design. -->

<!-- Last reviewed 2026-09-22 — no hook dispatch, registration, handler-chain or fail-open policy change. canonical/workflows/pre-push.yaml gains the blocking `rule-enforcement` gate, so the git pre-push hook that dispatches the gate runner also runs it; see WORKFLOW_RUNTIME.md. -->

<!-- Last reviewed 2026-10-20 — no hook dispatch, registration, handler-chain or fail-open policy change. The blocking `rule-enforcement` gate that the git pre-push hook dispatches now resolves each `file::test` reference in canonical/rules.yml to a test pytest would collect (read with `ast`, never imported), instead of checking only that the file exists, and fails on an empty or unreadable register; see WORKFLOW_RUNTIME.md for what it checks. The gate's id, tier and command are unchanged. -->

<!-- Last reviewed 2026-09-22 — no hook dispatch, registration, handler-chain or fail-open policy change. canonical/workflows/pre-push.yaml gains the blocking `agent-coverage` gate, so the git pre-push hook that dispatches the gate runner also runs it; see WORKFLOW_RUNTIME.md. -->

<!-- Last reviewed 2026-09-22 - A TRIGGER CAN NOW REACH A COMMAND. runtime/hooks/meta/on-prompt-route.py's trigger map entries gained a fourth field, `kind`, which is "skill" or "command". A command trigger is declared under packs.yaml's new `command_triggers` list - the same file the hook already read, so there is still one trigger source - and the routing block it emits names the command to run instead of a Skill(...) call. This exists because dissolving the ds-project pack would otherwise have deleted `resume:`, `continue:`, `what's next:` and eight more phrases along with the prose, when the capability behind them is `ds project state` and only the wrapper was going away. Saying Skill(...) for a skill that no longer exists would be worse than silence: the model would go looking. No change to hook registration, dispatcher wiring, ordering, or the fail-open guarantee; skill triggers emit exactly what they emitted before. The generated routing table gained a matching Command Routing section, so AGENTS.md does not tell an agent those phrases route nowhere. -->
<!-- Reviewed 2026-09-23 -- fix/hooks-follow-the-home: the tree sweep past core/ and interfaces/ (PR #802's stated follow-up) repointed nine hooks listed above -- on-post-tool-use, on-context-inject, on-edit-dispatch, on-first-run, on-memory-ingest, on-prompt-dispatch, on-prompt-validate, on-skill-metrics, on-stop-dispatch -- and runtime/lib/enforcement.py through core.config.paths.home_dir()/.state_dir() (or, for enforcement.py, its stdlib-only sibling runtime/lib/home.py) instead of a hardcoded Path.home() / ".dream-studio". The `~/.dream-studio/...` paths this doc names above are still the DEFAULT -- unchanged -- but DREAM_STUDIO_HOME (what `ds --home X` sets) now relocates them too, everywhere in this list, not only through the CLI. No hook registration, dispatch order, handler-chain, or fail-open policy change. -->

<!-- Reviewed 2026-09-23 — feat/the-lanes-get-their-answers-back: canonical/workflows/pre-push.yaml gains a blocking `lane-review` gate (py -m interfaces.cli.lane_review_gate). It resolves the branch's work order (wo-<shortid> or a uuid, as merge readiness does) and fails the push while that work order's lane review holds it -- no dispatch, an unanswered lane, or an open finding; a branch naming no work order is reported NOT GATED rather than passed. No hook registration, dispatcher wiring, handler paths, workflow execution model or fail-open policy changed. -->
<!-- Reviewed 2026-09-23 — no hook dispatch, registration, handler-chain or fail-open policy change. canonical/workflows/pre-push.yaml regains the blocking `docs-drift` gate (py interfaces/cli/contract_docs_drift_gate.py), removed in #752 and restored here because CI-only made drift surface from a 3-platform round trip instead of the push that introduced it; see WORKFLOW_RUNTIME.md. -->

<!-- Reviewed 2026-09-26 -- feat/gate-import-registry, round-2 fix: no hook runtime behavior change -- this fix is entirely inside core/gates/registry.py's gate-execution mechanism (pre-push, not the PreToolUse/Stop hook chain this file documents). Touched only because canonical/workflows/pre-push.yaml's header comment was corrected in the same commit, which this domain's source_patterns also match. -->
<!-- Reviewed 2026-09-26 -- feat/fail-open-census (H30): ONE new BLOCKING pre-push gate, `fail-open-census`, broadening the fail-open defect class `fail-open-probe` (2026-09-07, above) already guards. That gate catches ONE shape: a function-level permissive handler with an unguarded probe inside it. Two broader, more common shapes carry the same risk and were unguarded by anything: a bare `except: pass` (the error is caught and discarded -- nothing logged, nothing re-raised, nothing tells the caller), and an except handler whose last statement returns a falsy sentinel (None, bare return, False, 0, "", [], {}, ()) -- the caller cannot tell "legitimately found nothing" from "broke and nobody noticed", because both render identically. Measured 2026-09-21: 484 bare-except-pass + 258 falsy-return sites in product code (742 total); re-measured today at 831 combined sites once the AST walk's own precise definition was applied to the current tree. Neither count is realistically zero-able in one pass -- most existing sites are legitimate on inspection (a missing optional config file IS legitimately "return None") -- so this is a RATCHET exactly like lint_baseline.py's flake8 baseline: every site present when the baseline was written is tracked debt, not a release blocker, and the gate fails only on growth. Regenerate the baseline after fixing (or deliberately accepting) a new site: `py -m core.gates.fail_open_census --write-baseline`. No hook registration, dispatch order, PROTECTED_PATHS, handler-chain, tier semantics, or fail-open POLICY change -- this is a new detector for an old policy, not a new policy. -->
<!-- Reviewed 2026-09-26 -- feat/enforce-native-full-port (C11): `runtime/hooks/enforce-native` (scaffolded, undeployed, in #752) is now a complete drop-in port of `on-edit-enforce.py` -- candidate extraction (file_path/notebook_path/path, or Bash/PowerShell write-target regexes ported verbatim, five patterns not the bare `>`/`>>` a scaffold-era draft of decision.rs had), classify_path's fourth `exempt` kind (missing from that draft too), the authority reads (match_registered_project/in_progress_work_order/next_created_work_order) via `rusqlite` against the SAME tables and predicates, session-file recording, and the tier ladder including the `authority_source_edit` observe-only downgrade. `interfaces/cli/setup_hooks.py` gains `_native_enforce_command`/`_native_enforce_path`/`NATIVE_ENFORCE_BIN`, mirroring the existing `_native_enqueue_*` trio exactly (optional binary, Python fallback, `hook_identity` treats both spellings as one hook). `runtime/hooks/enqueue-native` gained a `lib.rs` (queue_path/escape_json/append_line) so the enforce crate links the tested queue-writer instead of a fourth hand-copy of it -- `ds-enqueue`'s own CLI behavior and its existing tests are unchanged, verified by running them before and after the split. No hook registration, dispatch order, tier semantics, or fail-open POLICY change -- same decision, same fallback contract, a second language. -->
<!-- Reviewed 2026-09-27 -- feat/skill-eval-coverage-census (E19): canonical/workflows/pre-push.yaml gains ONE new ADVISORY (not blocking) gate, `skill-eval-coverage-census` (py -m core.gates.skill_eval_coverage_census), placed after `test-suite`. It enforces enforce-or-declare (same convention as agent_coverage/rule_enforcement) over canonical/skill_eval_registry.json: every canonical/skills/**/SKILL.md file must have a status entry (no_output/covered/gap), and the gate fails only when a skill has NO entry at all or a `covered` entry names a test file that no longer exists -- it does not re-verify a covered claim is still behaviorally accurate, and does not classify a skill's real output itself (that judgment was a human reading all 104 files by hand). Advisory because a documentation/coverage gap is hygiene, not a correctness or fail-open-policy defect. No hook registration, dispatch order, PROTECTED_PATHS, handler-chain, tier semantics for any OTHER gate, or fail-open policy change. -->

<!-- Reviewed 2026-10-16 -- feat/installable-runtime: added "From an installed app (module mode)": hook commands `<app python> -I -X utf8 -m <module>`, two-step retirement of copied hook files (exit-0 stub, then delete), exact-shape ownership for replacing old Dream Studio commands, hook_identity's module spelling, and the refusal of a files-mode install into an app home. The checkout flow, dispatcher wiring, handler set and fail-open policy are unchanged. -->

<!-- Reviewed 2026-10-19 -- fix/stop-hook-timeouts-and-inflight-log: two additions so a hung Stop hook is bounded and visible. (1) hooks_template.json gives all three Stop hooks `"timeout": 60`; a hook registered with none may block a turn for as long as the harness allows (dispatcher processes were found 63 minutes old). `merge_settings` skipped a hook already installed by command, so the timeout never reached an existing install; it now fills in a MISSING timeout on the installed hook and never overwrites one the operator set. (2) `dispatch_helpers.inflight()` leaves state/hook-inflight/<pid>-<handler>.json for exactly as long as a handler runs, wired into `dispatch_tracking.run_handlers` and `on-stop-dispatch`. hook-timing.jsonl is written when a handler RETURNS, so a hung or killed handler is absent from it by construction (on-session-end read 4-14 ms there while holding the turn for minutes). A marker that survives is a handler that never finished; `ds analytics` lists them (`hook hangs:`; harvest_hook_timing()["unfinished"], 120 s floor so a running handler is not listed, markers older than 7 days pruned). Markers are files, not extra timing rows, because the harvester averages every row. Marking is fail-open: it can never raise or block a hook. No change to hook registration order, dispatcher wiring, handler set, the timing log format, or the fail-open policy. hooks/hooks.json is a separate hand-written legacy manifest and is unchanged. -->

<!-- Reviewed 2026-10-19 -- fix/session-end-analyzers-background: the Stop hook no longer runs the learning-loop analyzers. `end_session()` used to call the friction harvester, gap classifier, workflow-pattern analyzer and retroactive validator inline, under a comment that said "non-blocking" (it described failure handling, not latency). The pattern analyzer runs a json_extract over every row of the events table (525k rows, a 1.5 GB studio.db) and was measured past three minutes; Claude Code waits for Stop hooks, so every turn ended in a hang, and stuck dispatcher processes were found 63 minutes old. Because the `session-ended-<id>` sentinel is written only after `end_session` returns, a killed scan left no marker and the next turn started it again. Now: `end_session()` closes the row and emits the event only; the analyzers live in `run_session_end_analyzers()` (event_writer_sessions.py, exported through studio_db/event_writer, order pinned by test_wo_learn_gap_loop); `on-session-end` enqueues the session under state/session-analysis-pending/ and starts `on-session-end.py --analyze` fully detached (all three std handles redirected so no pipe is inherited; DETACHED_PROCESS + breakaway from the hook's job object on Windows, start_new_session elsewhere). The worker takes state/session-analyzers.lock (kept fresh by a 30 s heartbeat thread, stale after 10 minutes without one, so a hard-killed worker stops blocking analysis in minutes and a long scan keeps its lock; age rather than a pid probe because os.kill(pid, 0) terminates the process on Windows; the steal is an atomic rename so two workers cannot both take it), drains every pending session in one pass, and CLAIMS each session before analysing it, so a killed worker leaves nothing that causes a retry. The pattern scan is global, so it runs once per DS_PATTERN_ANALYSIS_MIN_INTERVAL_S (default 6 h) and is stamped before it starts. Cost is recorded in hook-timing.jsonl as event SessionAnalysis; a failure is written to ~/.dream-studio/diagnostics/session-analyzers.log. DS_SESSION_ANALYSIS=0 disables the whole hand-off (queue and spawn). An undecodable queue file is dropped, and a malformed DS_PATTERN_ANALYSIS_MIN_INTERVAL_S falls back to the default instead of failing the hook at import. The trade is freshness: pattern signals can lag by up to the interval; nothing reads them at stop time. An incremental (watermarked) pattern scan is NOT part of this change. No change to hook registration, dispatcher wiring, handler order or the fail-open policy; the fail-open census count is unchanged (on-session-end.py keeps its four sites, event_writer_sessions.py keeps its nine, line numbers re-pinned). -->

<!-- Reviewed 2026-10-19 -- fix/route-bare-phrase-triggers: on-prompt-route's `_read_triggers` now gives EVERY trigger a trailing colon. Only the unquoted-YAML branch did before, so quoted metadata triggers stayed bare ("why does", "how does", "ios", "hpa", "readme": 83 of 220) and the substring match fired on ordinary prose -- a question about the Stop hooks was routed to ds-core explain by the phrase "why does". The documented contract (the generated AGENTS.md routing table) already spells them `why does:`, `iOS:`, `dbt:`, so this brings the hook into line with the doc rather than changing the doc. test_every_trigger_in_the_map_is_a_colon_form guards the unknown next quoted trigger. No change to hook registration, dispatcher wiring, ordering, the trigger map's source (packs.yaml + metadata.yml) or the fail-open guarantee. -->

<!-- Reviewed 2026-10-20 -- canonical/workflows/pre-push.yaml: the `pin-tests` gate gains tests/unit/test_pack_self_contained.py and the `instruction-commands` gate also resolves `ds` subcommands against the real argparse tree (see docs/WORKFLOW_RUNTIME.md for the detail). Both are pre-push gate mechanics, not the PreToolUse/Stop hook chain this file documents: no hook registration, dispatch order, PROTECTED_PATHS, handler chain, tier semantics for any other gate, or fail-open policy changed. -->

<!-- Last reviewed 2026-10-21 -- no hook dispatch, registration, handler-chain or fail-open policy change. canonical/workflows/pre-push.yaml's blocking `test-isolation` gate now also fails a TEST that reads the operator's home, ~/.claude, a sibling checkout or this clone's git refs without redirecting the home, and `pin-tests` gains two files that prove it; see WORKFLOW_RUNTIME.md. The test suite's own guards changed in tests/conftest.py (every test starts in the repository root; the isolation environment is restored and the leaking test failed; the git-repository guard compares core.bare/core.worktree rather than the whole shared .git/config) -- none of that is the hook chain this file documents. -->

<!-- Reviewed 2026-10-21 -- canonical/workflows/pre-push.yaml: the blocking `rule-enforcement` gate that the git pre-push hook dispatches now answers for a DIRECTORY run of pytest, not pytest given a file by name (it reads --ignore/--ignore-glob/--deselect in addopts, norecursedirs, testpaths and conftest collect_ignore, and fails what it cannot evaluate), and the `pin-tests` gate gains four test files that hold its resolver beside pytest's own collection; see WORKFLOW_RUNTIME.md for what is and is not modelled. Pre-push gate mechanics, not the PreToolUse/Stop hook chain this file documents: no hook registration, dispatch order, PROTECTED_PATHS, handler chain, tier or command of any gate, or fail-open policy changed. -->

<!-- Reviewed 2026-10-21 (second note) -- canonical/workflows/pre-push.yaml and interfaces/cli/impact_tests_gate.py: the `rule-enforcement` gate's resolver now also refuses what a second review found pytest never collects (dataclasses, builtin and Enum bases, abstract classes, properties, files that provably raise on import) and accepts what it wrongly refused, and its remaining false accepts and refusals are listed and pinned; the pr-smoke impact selection now includes the rule-enforcement tests when the register, pytest configuration, a conftest or a register-named test changes. See WORKFLOW_RUNTIME.md for the lists. Pre-push gate and CI selection mechanics, not the PreToolUse/Stop hook chain this file documents: no hook registration, dispatch order, PROTECTED_PATHS, handler chain, tier or command of any gate, or fail-open policy changed. -->

<!-- Reviewed 2026-10-21 (third note) -- canonical/workflows/pre-push.yaml and interfaces/cli/impact_tests_gate.py: the `rule-enforcement` gate's resolver now judges a bare file reference for its content, reads standard-library bases from the interpreter, follows the test run's own helper imports for provable import failures, matches every pattern as a Linux checkout would on any platform, and treats more conftest behaviour (raising, changing collection settings, more session hooks) as untrusted; the impact selection recognises a register-named test under any testpaths entry. Its remaining false accepts and refusals are listed in WORKFLOW_RUNTIME.md and pinned against pytest. Pre-push gate and CI selection mechanics, not the PreToolUse/Stop hook chain this file documents: no hook registration, dispatch order, PROTECTED_PATHS, handler chain, tier or command of any gate, or fail-open policy changed. -->

<!-- Reviewed 2026-10-21 -- #927: hooks/git/pre-push now sets DREAM_STUDIO_GATE_INVOCATION=pre_push_hook on the one command it runs, so a gate that records a bypass can say it ran from the git hook (see docs/WORKFLOW_RUNTIME.md, 'Who started the gates'). This is the git pre-push hook, not the PreToolUse/Stop hook chain this file documents: no hook registration, dispatch order, PROTECTED_PATHS, handler chain, tier semantics or fail-open policy changed, and the hook still exits with the gate runner's status. -->
