# Troubleshooting

This guide covers installed Dream Studio behavior for local users. It avoids cleanup instructions that delete unknown files or mutate
live SQLite state.

## Command Cannot Find State

Symptom: a command reports that SQLite authority is missing.

Check:

- Confirm `--home` or `DREAM_STUDIO_HOME` points at the intended Dream Studio
  home.
- Run `ds validate` with the same `--source-root` and `--home`.
- For a throwaway home, run `ds --home <temp-home> migrate init`.

Do not copy files from another runtime home unless a restore plan has been
approved.

## Refusing To Create A New, Empty Authority

Symptom: a command fails with `Refusing to create a new, empty authority at
<home>/state/studio.db`.

The home has had an install (`state/installed-version` or an integration manifest)
but its authority file is gone, empty or not a SQLite database. Creating it would
replace the projects, work orders and history with an empty database: on 2026-09-23
an operator's authority was lost exactly that way, when a path resolved to a missing
studio.db and a connection quietly created an empty one. Restore it:
`ds --home <home> restore <dir> --execute` for a backup directory holding `studio.db`
(`ds self-install` writes these under `state/backups/self-install-*`), or copy a
`state/backups/studio-pre-*.db` or `state/studio.db.bak` file to the authority path.
The refusal lists the backups present and what each holds. Only to start over
deliberately, set `DREAM_STUDIO_CREATE_AUTHORITY=<path of that studio.db>` and run
`ds --home <home> migrate init`, which creates a new, empty authority at the released
schema; with the variable naming that file, nothing reports the authority as lost.
If the file is there but SQLite cannot read it, `migrate init` refuses it: move it aside
first (rename it; it may be the only copy). Afterwards unset the variable and record
the new authority's baseline with `ds --home <home> doctor --record-counts`.

`Refusing to create ...: no migration files were found` means the install is
incomplete; reinstall with `ds self-install --repo <checkout> --execute` (`--repo` is needed
when the installed `ds` runs it).

## Doctor Warns About Row Counts

`ds doctor` reports `checks.authority_data`: row counts of projects, work orders,
tasks and events. A table with zero rows is a note. A warning (status
`attention_required`, exit 1) is a count below the baseline in
`state/authority-counts.json`, an unreadable or missing authority in an installed home,
or an installed home whose authority is empty with no counts ever recorded. Compare
against the newest backup before doing anything else. `ds doctor --record-counts` (and every `ds self-install`)
records a new baseline; a plain `ds doctor` writes nothing.

## MCP Server Will Not Start

`ds mcp serve` defaults to `127.0.0.1:8788`; it used 8765, which other local MCP
tooling also uses. Pass `--port` to choose another.

## Current Directory Assumptions

Symptom: a command only works from the Dream Studio repo.

Check:

- Use `--source-root <dream-studio-source>` explicitly.
- Use `--home <dream-studio-home>` explicitly for installed or rehearsal state.
- On Windows, prefer the plain-command launcher `ds.cmd`. In a home with an
  installed app (`ds self-install`), the launcher calls `<home>\bin\ds.cmd`, which
  runs the current app; it never points back at a checkout.
- For packaged installs, verify `DREAM_STUDIO_SOURCE_ROOT` and
  `DREAM_STUDIO_HOME`.

Commands are expected to work from outside the repo.

### The launcher picked the wrong Python

Symptom: `ds` fails before it starts with `ModuleNotFoundError` (often
`jsonschema`), or with "No working Python found".

The Windows launchers (`ds.cmd` and `ds.ps1`) use the first Python that actually RUNS, in this order:

1. `DS_PYTHON`, when set -- set it to the interpreter you installed Dream
   Studio's requirements into to take the guess out entirely.
2. For an installed launcher, the absolute Python that ran the install.
3. `python` on PATH.
4. `py -3` -- the Windows launcher's default is the newest Python installed,
   which on a machine with several may not be the one holding the requirements.
5. `python3`.

A Microsoft Store alias stub (bare `python` on a stock Windows box, which
prints "Python was not found" and exits 9009) never counts: every candidate is
run once before it is used.


Use `ds version` to confirm the source/runtime resolver, `ds doctor` for
read-only health checks, and `ds repair` for a non-mutating repair plan. These
commands do not perform cleanup, live SQLite writes, or destructive repair.

## Installed ds Fails With ModuleNotFoundError: No module named 'compat'

Symptom: `ds` from a `pip install`ed wheel exits on `import compat`, or runs but
never validates an event.

Wheels built before 2026-10 left out the top-level `compat` module, the `config`
package and every runtime data file. Rebuild from a current commit; the wheel now
ships them (`pyproject.toml` package data and `[tool.dream-studio]
shipped-root-data`, copied by `setup.py`).

## Analytics Import Shows No Data

`ds analytics-ingest --file <payload>` is a dry run. Add `--execute` only when
you intend to write normalized records to the selected SQLite authority. Verify
the same `--home` is used for ingest and dashboard/API checks.

If a payload omits a section, Dream Studio should show an honest empty state
for that section. Do not create placeholder projects, fake dependency edges,
fake costs, or synthetic findings to make a dashboard look populated.

## Restore Requested

Use `ds restore-check` first. It inspects a backup and does not restore or delete
data. To restore, `ds restore <backup>` (no
flags) validates and plans; `ds restore <backup> --execute` takes a pre-restore
backup of current state first, then replaces the state-tier databases from the
chosen backup. Live update, cleanup, or deletion of other scopes needs a separate
approved scope.

## Secrets And Auth Files

Do not inspect or print secrets, auth tokens, cookies, private keys, or provider
credentials while troubleshooting. If a path looks like an auth store, classify
it as sensitive and route to operator review.

## Project Continuation Lacks PRD Context

Check `/api/shared-intelligence/prd-authority` and Project Details. A safe
continuation packet should include the current PRD version, milestone, active
Work Order, assumptions, known unknowns, relevant change orders, validation
expectations, and stop gates. If those are missing, formalize or review PRD
authority before continuing implementation.

<!-- Last reviewed 2026-05-20 — repo-wide `py -m black .` formatting applied; no behavior or policy change required here. -->

<!-- Last reviewed 2026-05-20 — pipeline optimization landed (migration 057 extends ds_work_order_types with workflow_template, precondition_skill, task_generator, resolution_instructions; CLI gains `ds project state` single-query, auto-advance, gotcha injection, brief mode); doc policy unchanged here. -->

<!-- Last reviewed 2026-05-20 — A1 extraction: 22 CLI handlers refactored into importable functions under core/projects, core/work_orders, core/design_briefs, core/milestones, core/skills, core/health. ds.py wrappers are now thin (call function, print result, return exit code). No policy or contract change in this doc. -->

<!-- Last reviewed 2026-05-20 — A2.1: `_work_order_start` decomposed into `read_work_order_brief`, `write_work_order_context`, `start_work_order` under `core/work_orders/start.py`. Stdin y/N prompt removed from the pure path; CLI wrapper preserves the legacy stderr warning + non-TTY auto-accept for operator terminals. No policy or contract change here. -->

<!-- Last reviewed 2026-05-20 — A2.2: `_work_order_close` decomposed into `run_gate_check`, `check_close_gates`, `close_work_order` under `core/work_orders/close.py`. `_run_gate_check` lifted out of `interfaces/cli/ds.py`; `core/projects/queries.py` now imports the predicate directly. CLI wrapper re-emits `[gate.bypassed] WARNING:` to stderr from the returned `bypassed_gates` list for operator-terminal parity. No policy or contract change here. -->
<!-- Last reviewed 2026-05-20 — A2.3: `_project_start` decomposed into the `start_project` composer under `core/projects/start.py`, which orchestrates `set_active_project` (mutations) + `get_next_work_order` (queries) + `start_work_order` (work_orders/start). CLI wrapper converts the compound result dict into the legacy operator-facing summary; no policy or contract change here. -->
<!-- Last reviewed 2026-05-20 — A2.4: `_skill_invoke` (heaviest CLI handler) decomposed into `load_skill_content` + `record_skill_invocation` + `seed_gate_artifact_files` under `core/skills/invocation.py`. Duplicate `_load_packs` / `_SKILL_SPECIFIER_RE` / `_SKILL_FM_RE` removed from `interfaces/cli/ds.py`; the canonical `_load_packs` lives in `core/skills/queries.py`. Phase A3 workflow runner can now compose these three functions directly. No policy or contract change here. -->
<!-- Last reviewed 2026-05-20 — A2.5: `_design_brief_create` lifted to `create_design_brief` in `core/design_briefs/mutations.py` (returns dict with brief_id, project_id, status, next_step). CLI wrapper preserves the legacy `Draft brief created:` stdout line. A2.4's lazy `from interfaces.cli.ds import _design_brief_create` in `core/skills/invocation.py` is now a direct `core.design_briefs.mutations` import. No policy or contract change here. -->
<!-- Last reviewed 2026-05-20 — A2.6: `_design_brief_lock` lifted to `lock_design_brief` in `core/design_briefs/mutations.py` (returns dict with brief_id, status='locked', locked_at; ok=False/error for missing brief). CLI wrapper preserves the legacy `Brief <id> locked.` stdout line and exit-1 JSON path. No policy or contract change here. -->
<!-- Last reviewed 2026-05-20 — A2.7: `_milestone_close` lifted to `close_milestone` in `core/milestones/close.py`. Pure function returns one canonical result dict across every path (missing milestone / open WOs / gate failures / forced bypass / success); CLI wrapper preserves the legacy mixed-format operator output (JSON for failures, plain-text on success, `[gate.bypassed] WARNING:` stderr on force). No policy or contract change here. -->
<!-- Last reviewed 2026-05-20 — A2.8: `_update_command` no longer self-shells via `subprocess.run(['ds','integrate','install','claude_code','--execute'])`; instead it calls `ClaudeCodeInstaller.install('execute')` directly in-process, mirroring the `ds integrate install` code path. Skips interpreter respawn, keeps tracebacks intact, and lets callers patch the installer with `unittest.mock`. Final A2 handler. No policy or contract change here. -->
<!-- Last reviewed 2026-05-20 — A6.3: `_project_delete` lifted to `delete_project` in `core/projects/mutations.py` (returns dict; CLI wrapper preserves the `--confirm` operator-facing text). New `ds-project:manage` mode under `canonical/skills/ds-project/modes/manage/` wraps `get_project_list` + `set_active_project` + `deactivate_project` + `delete_project` per the AI-presents-from-database discipline. Final A6 PR. No policy or contract change here. -->
<!-- Last reviewed 2026-05-20 — B.3: `ds workflow run pre-push --non-interactive` dispatches to `core.gates.pre_push.run_pre_push_gates()` instead of the model-driven workflow engine; new `ClaudeCodeInstaller.git_repo_root` parameter is opt-in so tests do not write to the operators .git/hooks/. CLI passes cwd when .git/ is present. No policy or contract change here. -->

<!-- Last reviewed 2026-05-21 — Platform profile troubleshooting added: if `ds doctor` reports shell-incorrect command hints or `~/.dream-studio/state/platform.json` is missing, re-run `ds doctor` to redetect and overwrite the profile. Override path via `DS_PLATFORM_PROFILE_PATH` for test or rehearsal environments. The profile is not SQLite authority; corruption or deletion is non-destructive and self-healing on the next `ds doctor` run. -->

<!-- Last reviewed 2026-05-21 — TA0 SDLC entity creation events: interfaces/cli/ds.py change in this PR is a CLI handler refactor only. _project_register now delegates to core.projects.mutations.register_project() instead of containing an inline INSERT. This aligns the CLI with the A2 refactor pattern already applied to all other project/milestone/work-order handlers. No new CLI surface, no new permissions, no installer change, no runtime path change, no adapter boundary change. No policy or contract change in this doc. -->

<!-- Last reviewed: TA2 (2026-05-22) — no structural change required for this workstream -->

<!-- Last reviewed 2026-05-22 — TA3 reviewed; no changes required for this doc. -->

<!-- Last reviewed 2026-05-22 — Phase 18.1.5: projection runner troubleshooting: if `ds projection daemon status` shows a stale PID (process no longer running), use `ds projection daemon stop` to clear it. If projection_dead_letter accumulates, use `ds projection dead-letter list` to inspect and `ds projection dead-letter retry <event_id>` to re-queue after the root cause is fixed. Dead-letter events do not block the daemon — the runner continues processing other events while dead-lettered events await manual review. Use `ds projection rebuild <name>` to replay all canonical events into an L3 table after a schema fix. -->


<!-- Last reviewed 2026-05-23 -- Phase 18.1.7: ds_* project-spine tables renamed to business_* via migration 070. No policy or boundary change in this doc; runtime table names updated. -->


<!-- Last reviewed 2026-05-24 — Phase 18.1.13: ds validate and ds doctor --help text updated to explicitly identify each command's health-check plane. ds validate description now reads: DB authority plane (schema version, migrations, module profiles). ds doctor description now reads: Claude Code integration plane (skills, agents, hooks, routing, version). Each help text cross-references the other command. README.md health-checks section expanded; docs/operations/fresh-install-validation.md updated to require both commands. No runtime behavior change. No new CLI surface. No policy or contract change in this doc. -->

<!-- Last reviewed 2026-05-26 — Phase 18.1.15b: ds.py updated to read skip_hook_install from config.json in _integrate_dispatch. No changes to the installed runtime contract, adapter routing, or global command surface described in this doc. -->

<!-- Last reviewed 2026-05-27 — Phase 18.2.5: ds.py gains --include-deleted flag on ds project list subcommand to surface soft-deleted projects. No changes to installed runtime paths, adapter routing contracts, global command surface, productization lifecycle, or platform hardening policy described in this doc. -->

<!-- reviewed: 2026-05-30, migration 084 (project model unification A2). reg_projects deleted; business_projects is the sole project authority. Session hooks now use marker-based UUID resolution. No semantic changes to this document required. -->

<!-- reviewed: 2026-05-30, brownfield vertical slice migration 085. Stack profile + security_scan_runs. No semantic changes required to this document. -->

<!-- 2026-06-01: security_scan_runs → scan_runs, security_findings → findings, security_scan_deltas → scan_deltas (migration 089); brownfield intake prompt added; proving-index.md added. -->

<!-- 2026-06-05: Phase 18.6.2 reviewed — module_contracts.py removed project_health_scorecards and project_readiness_scorecards from analytics_only read_dependencies (tables dropped in migration 099). No semantic change to this document required. -->

<!-- 2026-06-05: Wave 2 career annihilation — career_ops module, 15 career_* tables (migration 100), ds-career skill pack, /career-ops route, career_ops contract+profile, and career expert workflow removed. capability_center/scoped_agents/github_repo_intake unchanged. Removed the "Career Ops Is Disabled" troubleshooting section (module no longer exists); the "career-private data" exclusion in "Scoped Agent Context Looks Too Small" stays as a deny-by-default privacy class. -->

<!-- 2026-06-06: Wave 6 — 13 verified-dead tables dropped (migration 101). no semantic change required. -->

<!-- reviewed: 2026-06-06, WO-C orphan rot sweep. core/module_contracts.py: removed dead test file reference from 3 module validation_tests lists. No troubleshooting guidance affected. No semantic change required. -->

<!-- Last reviewed 2026-06-07 — WO-F prd_* cluster drop (migration 103): migration 103 drops the entire prd_* cluster (prd_documents, prd_plans, prd_tasks, prd_sessions, prd_handoffs, session_tasks, prd_version_records, prd_amendment_records, prd_route_reconciliation_records) and the views vw_prd_progress and vw_task_details. AD-10 decision: business_projects IS what PRD was. All prd_* callers removed from studio_db.py, prd_authority.py (deleted), routes/prd.py (deleted), analytics_ingestion.py, module_contracts.py, dashboard_freshness.py, contract_atlas.py, contract_registry.py, project_intelligence.py, shared_intelligence.py, resume_from_handoff.py, and migrate_prd_schema.py (deleted). -->

<!-- reviewed 2026-06-26: migration 128 dead-tables removal — no content changes required -->

<!-- reviewed 2026-06-27: Wave 1 migration 130 — module_contracts.py: removed artifact_records from telemetry module owned_tables (table dropped in migration 130; 0 rows, aspirational telemetry). No installed adapter runtime behavior, state, routing, or productization change. No semantic change required. -->

<!-- Last reviewed 2026-06-27 — Wave 2 substrate realignment (migration 131, worktree-agent-a910d590fedb5c672): no troubleshooting-guidance change. migration 131 drops 24 dormant tables and their dead writers/readers; the removed alert_history /alerts/history+/analytics routes, the retired execution-graph CLI (dream_exec.py/exec_graph.py), and the pending_audits advisory were never reachable from a supported command, so no operator-facing diagnostic path changes. -->

<!-- Last reviewed 2026-06-28 — Batch 1 canonical-first migration (migration 133): no troubleshooting-guidance change. migration 133 drops 4 dead violator tables (compliance_review_flags, release_readiness_records, policy_decision_records, guard_events) — none had live production writers or operator-facing diagnostic paths. -->

<!-- Last reviewed 2026-07-04 — migration 139 (WO-AI-SPINE, AD-5): no troubleshooting-guidance change. migration 139 drops decision_records, outcome_records, and dashboard_attention_items (0/2/0 production rows; pure duplication of the execution_events row their writers in core/telemetry/emitters.py already wrote) — none had operator-facing diagnostic paths. -->

<!-- Reviewed 2026-07-05 — WO 6d978483 (PEP 585/604 modernization [2/2]): source files in this domain received mechanical type-annotation modernization only (PEP 585 builtin generics, PEP 604 unions, datetime.UTC) via ruff UP safe autofixes. No contract, behavior, schema, routing, API-shape, or CLI-surface change — reviewed, no doc content change needed. -->

<!-- Last reviewed 2026-07-15 — WO-SCHEMALEAN (migration 147): capability_route_records dropped; the removed GET /api/shared-intelligence/capability-routes route (permanently empty) is no longer a surface. No troubleshooting-flow behavior change. -->
<!-- Reviewed 2026-09-23 -- fix/home-means-home: every default Dream Studio home in core/ and interfaces/ now resolves through core.config.paths.home_dir() -- DREAM_STUDIO_HOME, else ~/.dream-studio, not created by resolving -- instead of each module spelling Path.home() / ".dream-studio" itself. With DREAM_STUDIO_HOME unset nothing moves: the default is the same directory. With it set (as `ds --home` sets it) these defaults now follow it: the installed runtime's default home (core/installed_runtime.py); a wrong home now shows up as DREAM_STUDIO_HOME, not as the OS home. The live-authority check and its backup in sqlite_bootstrap deliberately still recognise the operator's real home. No schema, table or command-surface change. -->
