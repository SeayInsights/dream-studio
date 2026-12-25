# Contract Atlas

Lifecycle status: foundation_active

The Contract Atlas is Dream Studio's private-by-default map of its own system
contracts. It explains what each layer, module, interface, runtime profile, and
adapter projection is allowed to own, what it can only derive, and which docs
must be refreshed when meaningful source changes occur.

## Authority Boundary

The Contract Atlas is a derived view. It does not create routing authority,
database authority, cleanup authority, adapter execution authority, or release
approval.

Current implementation:

- `core/shared_intelligence/contract_atlas.py` builds the atlas read model.
- `core/shared_intelligence/contract_registry.py` defines the contract domains
  and changed-file-to-docs impact mapping.
- `core/shared_intelligence/contract_atlas_lifecycle.py` builds the freshness
  manifest that ties private atlas refresh, sanitized public export refresh,
  maturity ledger validation, docs drift, PRD/README impact detection, and
  leakage checks together.
- `/api/shared-intelligence/contract-atlas` exposes the atlas for local
  dashboard and tooling consumption.
- `/api/shared-intelligence/contract-atlas/freshness` exposes the lifecycle
  freshness manifest without writing exports or SQLite rows.
- If no `project_id` is supplied, the Contract Atlas defaults to the local
  Dream Studio project scope (`dream-studio`) so adapter projection staleness is
  compared against the same generated project-scoped files used by the active
  clean checkout. Callers can still pass an explicit `project_id` for scoped
  inspection.
- `interfaces/cli/contract_docs_drift_gate.py` blocks release closure when
  impacted contracts or docs are stale.
- `interfaces/cli/contract_atlas_lifecycle_gate.py` validates the atlas
  lifecycle, maturity ledger, docs/PRD/README impact detection, and sanitized
  public-export leakage boundary in an isolated temp runtime.

## Registry Foundation

The registry currently tracks these release-blocking domains:

- Contract Atlas
- Shared intelligence and adapter projections
- AI adapter task attribution and outcomes
- SQLite schema and authority
- Installed adapter runtime and global router
- Dashboard runtime and read models
- Workflow and hook runtime
- Security-by-default lifecycle gate
- Secure production readiness gate
- Release gate and publication boundary
- External project validation pipeline
- Docker module runtime boundary
- Long-run multisession operational validation
- Expert skills and workflow system
- Platform hardening sequence
- Work orders engine → DS-Workorder skill surface
- Projects engine → DS-Project skill surface
- Milestones engine → DS-Milestone skill surface

Agent and skill definitions, workflow templates, their pack manifest, and Claude
marketplace plugins belong to the independent `dream-agent-skills` catalog. Studio
tracks its harness policies and the optional adapter boundary. Changes to
`canonical/policies/pre-push.yaml` require a same-change-set refresh of `STRUCTURE.md`;
catalog content changes are validated in the catalog repository.

Each domain declares:

- source patterns;
- contract refs;
- documentation refs;
- required docs that must be refreshed with meaningful source changes;
- public/private export boundary;
- freshness policy.

### Wave 7 required-doc-ref friction-prune (2026-06-06)

Wave 7 narrowed the `required_doc_refs` couplings to remove the multi-domain
stamp fan-out that produced content-free review stamps (the PR #176 pattern).
This was a continuation of the established O1/O2 evidence-based pruning, not a
new policy. Approximately 18 `required_doc_refs` entries were removed across ten
domains:

- `docs/architecture/contract-atlas.md` is now required only by its home
  Contract Atlas domain (was fanned out to seven domains). It remains a
  `contract_refs`/`docs_refs` reference elsewhere.
- `docs/architecture/dream-studio-dashboard-projection-mapping.md` is no longer a
  required ref in any domain. The Dashboard runtime domain's required anchor was
  swapped to the product-facing `docs/contracts/dashboard-projection-model-contract.md`
  (already a contract ref). The mapping doc stays repo-tracked (it is cited as
  evidence in `core/shared_intelligence/maturity_ledger.py`) and remains a
  non-blocking `contract_refs`/`docs_refs` entry.
- `docs/README.md` was removed from all required sets (O1 README precedent:
  README accuracy is a release-boundary judgment, not a per-PR mechanical
  coupling).
- `docs/PUBLICATION_BOUNDARY.md` and `docs/operations/lint-format-baseline-policy.md`
  are kept gated only in the Release gate and publication boundary domain.

Wave 7 also ungated the List A build-process docs from their domains. Four of
them were moved to internal planning docs and are no longer repo-tracked:
`task-attribution-and-outcomes.md`, `prd-authority-lifecycle.md`,
`long-run-multisession-operational-validation.md`, and
`independent-configuration-model.md`. Three List A docs that were code-coupled
stayed repo-tracked but were ungated from `required_doc_refs`:
`product-readiness.md` (Phase 14B baseline test + `scripts/dev.ps1` target),
`platform-hardening-sequence.md`, and the dashboard mapping doc (both cited as
maturity-ledger evidence).

## Maturity Ledger

The atlas includes a current maturity ledger for major Dream Studio areas. Each
area is classified as one of:

- `hardened`
- `runtime_validated`
- `tested_only`
- `designed_not_proven`
- `stale`
- `blocked`
- `not_started`
- `manual_review_required`

Every ledger row must include evidence refs, validation refs, owner/source,
known gaps, next action, whether it can be claimed publicly, and whether it can
be used operationally. This prevents Dream Studio from claiming live Claude,
Codex, Docker, external-project, or release behavior that is only designed or
tested in isolation.

The installed runtime model, module profiles, major module contracts, final
productization closeout, and long-run multisession validation are first-class
atlas sections. They declare the source/state split, global command surface,
adapter-router read model, per-profile dependency expectations, release gate
hash guard, and explicit module boundaries so installed Dream Studio behavior is
visible without making the atlas an installer, mutator, or live-state authority.

Installed platform productization is tracked through the installed adapter
runtime and global router contracts. The atlas treats `ds.cmd`, `ds.ps1`, and
`ds install-command` as installed command-surface contract inputs so plain
`ds` behavior stays visible in drift checks without making the atlas an
installer or runtime mutator.

Dashboard launch behavior is also part of the installed command-surface
contract. The atlas should distinguish `ds dashboard --status` as the safe
readiness/default mode, `ds dashboard --serve` as the foreground local server
mode, `ds dashboard --open` as the browser convenience mode, and
`ds dashboard --check` as the route-health validation mode.

## AI Usage Accounting

The Contract Atlas now exposes `adapter_usage_accounting` as a derived section
backed by `ai_adapter_accounting_profiles`, `ai_usage_operational_records`, and
`token_usage_records`. This section records adapter billing modes, token
visibility, cost visibility, usage source, confidence, operational value
signals, and task attribution rollups without claiming provider billing
authority.

Plan/subscription adapters such as Claude Code subscription and Codex through a
ChatGPT plan show cost as `unknown` unless an explicit allocation profile is
configured. Token-metered/API-metered adapters can show reportable cost only
when provider metadata, provider export, billing API data, or an explicitly
marked estimate exists.

The atlas also exposes `task_attribution_model`, backed by
`task_attribution_records` and the existing execution, invocation, validation,
adapter-result, usage, security, and readiness tables. This model lets Project
Details, Work Order details, Adapter Usage, and Capability Center show which
AI/adapter did meaningful work, which skills/workflows were used, what files
and commands were recorded, what validation ran, what outcome occurred, whether
rework was needed, and what security/readiness impact was observed. It keeps
unknown model/provider values explicit and never infers fake token or cost
precision.

## Platform Hardening

The atlas exposes `platform_hardening`, backed by migration
`046_platform_hardening_authority.sql` and
`core.shared_intelligence.platform_hardening`. This section summarizes skill
evaluation harness readiness, policy/permission decisions, engineering
connector ingestion, privacy/redaction boundaries, opt-in local watchers,
sanitized team rollups, installer/distribution checks, and demo/case-study
packets.

The confirmed dependency graph maps the platform-hardening module to its SQLite
tables and to analytics-only ingestion. This keeps connector imports normalized
into current authority and prevents policy, demo, or team-rollup outputs from
becoming separate truth sources.
runtime domain. Installer, first-run setup, acceptance, backup, restore-check,
update-check, legacy install detection/migration, adapter repair,
rollback-check, uninstall-check, module profile selection, and troubleshooting
docs must drift with changes to the installed runtime or global command
surface, including repo-owned launchers such as `ds.cmd` and `ds.ps1`. The
atlas can describe and validate those contracts, but execution still belongs to
the `ds` command surface and explicit operator-approved runtime flows.

The security lifecycle gate is also a first-class atlas section. It maps the
47 enterprise security controls to the security review catalog, security skill,
project health, and release readiness while preserving the non-execution
boundary.

The secure production readiness gate is a first-class atlas section and
maturity input. It maps the security lifecycle gate plus production readiness
control families into project readiness, release readiness, remediation Work
Orders, and dashboard detail without turning the atlas into an execution engine.

Project portfolio maturity is reflected through the dashboard runtime,
security lifecycle, and secure production readiness contracts. All Projects and
Project Details may display current project authority, PRD authority, stack and
dependency evidence, security findings, 47-control status, production readiness
coverage, health, readiness, blockers, remediation, and evidence refs, but they
remain derived views. Legacy, demo, temp, placeholder, and unmapped findings are
classified for retention or manual review instead of being promoted into normal
operator cards.

Project Details now treats architecture and stack evidence as part of the
dashboard runtime/readiness contract. It can show safe read-only repo evidence,
module/runtime profile fit, confirmed dependency graph edges, inferred or
unverified dependency names hidden by default, validations, attention items,
known gaps, and next action. The atlas still treats dashboard output as derived:
no dependency edge is confirmed unless it comes from current authority such as
`pi_dependencies` with source/evidence refs.

External project validation is now tracked as a paused-by-default operational
contract. The atlas records that DreamySuite, Bill Stack, TORII, and future
external targets require explicit current target selection before read-only
intake, scoped approval before mutation, validation and commit policy before
commit, and separate approval before push or deploy. The pipeline can expose
derived dashboard cards and Work Order plans, but it does not inspect or mutate
target repos during planning.

Docker module profiles are tracked as optional runtime-boundary contracts. The
atlas records scanner, sandbox, adapter worker, ingestion worker, and
dashboard/API profile definitions with explicit SQLite path policy, no default
host writes, no competing authority database, approval before container
execution, and native/local fallback when Docker is unavailable.

The atlas also records the analytics-only ingestion contract. That contract
declares the standalone `analytics_only` profile, the dry-run-by-default
`ds analytics-ingest` command, the `/api/shared-intelligence/analytics-only`
status route, and the current SQLite authority tables it can import into when
explicitly executed. Hooks, agents, workflows, Claude, Codex, Docker, repo
mutation, and cleanup are not required for analytics-only operation.

The atlas records the GitHub CI/CD profile as a derived release-authority
section. That profile declares GitHub Actions as a lightweight remote
confidence layer, `pr-smoke` as the required PR check, manual `full-ci` as
remote parity evidence, and manual/tag-triggered release validation as release
evidence. The local Dream Studio release gate remains the heavy validation
layer, and unavailable Actions create a manual-review gap instead of blocking
ordinary local development.

`core.module_contracts` is the source-level registry for major module
boundaries: `core`, `telemetry`, `dashboard`, `security_only`, `token_only`,
`analytics_only`, `shared_intelligence`, `adapter_router`,
`adapter_projection`, `external_project`, `docker_optional`, and `full`. The
atlas exposes those contracts separately from lower-level telemetry dashboard
module declarations so product/runtime boundaries are not confused with
individual dashboard cards. `token_only` preserves unknown or plan-based costs
as unknown, `dashboard_only` shows unavailable optional data honestly,
`shared_intelligence` and `adapter_router` work without live Claude/Codex
execution, and Docker remains optional non-authoritative infrastructure.
The same contract payload is available directly at
`/api/shared-intelligence/module-contracts` for dashboard/API consumers that do
not need the full atlas.

The atlas also exposes `expert_workflow_system`, a derived section backed by
`core.shared_intelligence.expert_workflows`. It summarizes the expert workflow
catalog, overlap decisions, no-duplicate-skill policy, and authority write
targets. Confirmed dependency graph
edges map each expert workflow back to existing skill/workflow owners rather
than inventing a parallel skill system. The full catalog is available at
`/api/shared-intelligence/expert-workflows`.

The atlas now also exposes:

- `capability_center`, a derived skills/workflows/agents/controls/evaluations
  surface backed by authority tables and repo contracts;
- `scoped_agent_execution`, which declares agents as scoped workers and records
  forbidden context defaults;
- `github_repo_intake`, which records evidence-backed external repo evaluation
  outcomes and blocks unapproved code copy, dependency adoption, fork/vendor,
  or attribution-sensitive reuse.
- `prd_authority_lifecycle`, which reports PRD version lineage, lifecycle
  state, milestone authority, Work Order authority, change-order state, route
  reconciliation status, and the next safe action from SQLite authority.

The full PRD lifecycle read model is available at
`/api/shared-intelligence/prd-authority`. Contract Atlas treats this as
product-continuation authority: files are exports, `prd_documents` is a legacy
compatibility list, and material product changes require change-order or
amendment records before PRD/milestone/Work Order authority is updated.

## Drift Gate

The drift gate checks changed files against the registry. If source changes
impact a domain, the required contract or docs refs for that domain must be in
the same change set. This keeps Dream Studio from closing work that changed
code, schema, dashboard routes, workflows, hooks, adapters, or release behavior
while leaving the matching public docs stale.

The gate distinguishes:

- docs update required;
- docs reviewed and no change needed;
- PRD update required;
- README update required;
- Contract Atlas update required;
- publication boundary review required;
- private artifact risk detected.

The gate is intentionally scoped. It does not rewrite every doc blindly and it
does not require PRD updates for implementation details that do not change
product authority.

## Lifecycle And Export Refresh

Contract Atlas lifecycle management is generated from Dream Studio authority,
not maintained by hand. `ds contract-atlas-refresh` plans or writes explicit
exports to a caller-supplied directory. The command is dry-run by default,
does not mutate SQLite, and writes only when `--execute` is supplied.

The lifecycle manifest includes:

- private/internal Contract Atlas refresh status;
- public sanitized export refresh status;
- maturity ledger validation;
- docs, PRD, README, and publication-boundary impact detection;
- public-export private-data leakage checks;
- release-gate status for stale contracts, docs, and exports;
- dashboard/API freshness status.

Public exports must use `contract-atlas.public_sanitized.json` and may be
shared only after the leakage check passes. Private/internal exports are for
operator-local runtime or review directories only and are not repo-safe
artifacts.

Repo publication readiness is a release/publication gate input. Contract Atlas
tracks the publication/privacy maturity area and the release-publication domain
so changes to publication checks, history privacy classification, sanitized
exports, README/PRD alignment, or Apache-2.0 references require same-change-set
docs refresh and publication evidence review.

<!-- Last reviewed 2026-06-07 — WO-H hygiene & gate bookkeeping: contract_registry.py workflow_and_hooks source_pattern fix (workflows/** → canonical/workflows/**); no semantic change to contract atlas structure or domain boundaries. -->

## Export Boundary

The private atlas may include local repo paths and local surface status. Public
exports must be sanitized and must not include private runtime state, local
evidence paths, secrets, raw telemetry, backups, or operator-local config
contents.

Career data remains a deny-by-default private data class and is excluded from
public Contract Atlas exports. GitHub repo intake
evidence remains private until a sanitized adoption note is explicitly approved.

## Visual Layer

The current milestone establishes the foundation and release gate. A later
visual Contract Atlas dashboard can render the same registry, graph, scorecard,
and boundary report without inventing new dependency data.

<!-- Last reviewed 2026-05-20 — atlas sanitizer hardened against POSIX absolute paths and `.dream-studio/` substrings (core/shared_intelligence/contract_atlas.py); contract surface unchanged. -->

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
<!-- Last reviewed 2026-05-20 — B.3: git pre-push hook + installer wiring landed. `ds workflow run pre-push --non-interactive` dispatches deterministic gates; `ClaudeCodeInstaller.git_repo_root` opt-in plants `<repo>/.git/hooks/pre-push`. No policy or contract change in this doc. -->

<!-- Last reviewed 2026-05-21 — Platform config module added: `core.config.platform` is a new config helper alongside `core.config.database`. It is not a SQLite-authority module, not in the migration registry, and not a Contract Atlas domain source. It writes private local state to `~/.dream-studio/state/platform.json`. The Contract Atlas drift gate does not need a new domain for this module; its impact on `interfaces/cli/ds.py`, `core/installed_productization.py`, and `core/installed_runtime.py` is covered by the existing `installed_adapter_runtime` and `platform_hardening_sequence` domains. -->

<!-- Last reviewed 2026-05-21 — TA0 SDLC entity creation events: interfaces/cli/ds.py change in this PR is a CLI handler refactor only. _project_register now delegates to core.projects.mutations.register_project() instead of containing an inline INSERT. This aligns the CLI with the A2 refactor pattern already applied to all other project/milestone/work-order handlers. No new CLI surface, no new permissions, no installer change, no runtime path change, no adapter boundary change. No policy or contract change in this doc. -->

<!-- Last reviewed: TA2 (2026-05-22) — no structural change required for this workstream -->

<!-- Last reviewed 2026-05-22 — TA3 reviewed; no changes required for this doc. -->

<!-- Last reviewed 2026-05-22 — Phase 18.1.5 reviewed; no changes required for this doc. The projection framework is covered by the existing sqlite_schema_authority and installed_adapter_runtime registry domains. business_work_orders is an L3 derived table whose drift impact is captured by those existing domains. No new Contract Atlas domain required. -->


<!-- Last reviewed 2026-05-23 -- Phase 18.1.7: ds_* project-spine tables renamed to business_* via migration 070. No policy or boundary change in this doc; runtime table names updated. -->


<!-- Last reviewed 2026-05-24 — Phase 18.1.13: ds validate and ds doctor --help text updated to explicitly identify each command's health-check plane. ds validate description now reads: DB authority plane (schema version, migrations, module profiles). ds doctor description now reads: Claude Code integration plane (skills, agents, hooks, routing, version). Each help text cross-references the other command. README.md health-checks section expanded; docs/operations/fresh-install-validation.md updated to require both commands. No runtime behavior change. No new CLI surface. No policy or contract change in this doc. -->

<!-- Last reviewed 2026-05-26 — Phase 18.1.15b: no new contract domains; platform_hardening_sequence domain is unchanged. skip_hook_install is an implementation detail in ClaudeCodeInstaller, not a new domain surface. No policy or contract change in this doc. -->

<!-- Last reviewed 2026-05-27 — Phase 18.2.5: ProjectProjection added for project.created/activated/deactivated/deleted events; migrations 076 and 077 add event-tracking columns to business_projects. No platform hardening sequence changes, no publication boundary changes, no contract atlas or dashboard projection mapping changes. -->

<!-- Last reviewed 2026-05-28 — fix/linux-ci-failures-batch2: core/shared_intelligence/contract_atlas.py added to _skip_private_content_scan_path() in repo_publication_readiness.py. The file contains a backup-path regex pattern string used by the lifecycle gate, not a private content reference. No contract domain boundary change; no new domains registered; no contract atlas policy change. -->

<!-- Last reviewed 2026-05-29 — O2 (18.4-consolidation-followup-4): contract_registry.py updated to add sqlite_bootstrap.py to sqlite_schema_authority source_patterns (gap closed: migration runner now triggers schema-authority docs review) and a new schema_coherence_audit domain coupling schema_coherence.py to aspirational-schema-debt.md (gap closed: schema audit detector now triggers its own doc review, intentionally NOT coupled to migration-authority docs to avoid stamp-trap). Domain count: 15. No contract boundary policy change; these are under-coverage gap closures. -->

<!-- Last reviewed 2026-05-29 — O1 (18.4-consolidation-followup-5): contract_registry.py updated to narrow 4 over-broad stamp-trap domains. (1) shared_intelligence_adapters: CLAUDE.md removed (root project-instruction file; real adapter changes land in adapter-projections/**). (2) installed_adapter_runtime: interfaces/cli/ds.py removed (catch-all; installed-runtime surface defined in installed_runtime.py etc.). (3) platform_hardening_sequence: interfaces/cli/ds.py removed (same). (4) expert_workflow_system: broken workflows/** removed (wrong prefix; matches nothing); skills/** narrowed to skills/career/**. (5) release_publication_gate: README.md removed from required_doc_refs (per-PR stamps were content-free; README currency relocated to release-boundary checklist in PUBLICATION_BOUNDARY.md). Domain count unchanged (15). No new coupling introduced. Both directions verified: noise eliminated AND real coverage preserved per domain. -->

<!-- reviewed: 2026-05-30, migration 084 (project model unification A2). reg_projects deleted; business_projects is the sole project authority. Session hooks now use marker-based UUID resolution. No semantic changes to this document required. -->

<!-- reviewed: 2026-05-30, brownfield vertical slice migration 085. Stack profile + security_scan_runs. No semantic changes required to this document. -->

<!-- 2026-05-31: reg_projects deleted (migration 084); business_projects is canonical. pi_* tables dropped; project_intelligence and prd_authority updated to read detected_stack/stack_json from business_projects. -->

<!-- 2026-06-01: security_scan_runs → scan_runs, security_findings → findings, security_scan_deltas → scan_deltas (migration 089); brownfield intake prompt added; proving-index.md added. -->

<!-- 2026-06-01: guard_events table (migration 090), memory_entries taint tracking (migration 091), memory_taint.py module -->

<!-- 2026-06-01: guard Phase 3 — delta_guard, guard_metrics route, stub hardening -->

<!-- 2026-06-05: Wave 2 career annihilation — career_ops module, 15 career_* tables (migration 100), ds-career skill pack, /career-ops route, career_ops contract+profile, and career expert workflow removed. capability_center/scoped_agents/github_repo_intake unchanged. Removed the `career_ops_module` atlas-section bullet and the `career/application automation boundaries` clause from the expert_workflow_system summary; rewrote the export-boundary paragraph to state career data is a deny-by-default private data class (the removed Career Ops module is no longer named). -->

<!-- 2026-06-01: fix migration 089 view-drop-before-rename (vw_approach_patterns/vw_security_summary); fix v38 test fixture findings→security_findings -->

<!-- 2026-06-02: aggregate_metrics.db pipeline + /api/v1/metrics/aggregate + ML routes self-serve -->

<!-- 2026-06-03: Phase 19.2 friction signal harvester: migration 096 (ds_friction_signals + findings.dismissed_at/reason), FrictionSignalHarvester analyzer, session-end hook, dismiss endpoint, friction-signals read API. No contract atlas topology change. -->
<!-- 2026-06-05: phase-18-2 gap closure + popup refactor — no schema change, no migration; _repo_stack_evidence() removed from /details critical path; session_collector NULL project_id fix -->
<!-- 2026-06-05: Phase 18.6.2 reviewed — project_health_scorecards and project_readiness_scorecards dropped (migration 099). Contract Atlas, dashboard mapping, and product readiness docs are not affected; production_readiness_assessment_runs and related tables remain. -->

<!-- 2026-06-06: Wave 4+5 ghost-surface removal reviewed — realtime websocket layer (stream/metrics, connection_manager, broadcast feeder, 2 project_intelligence ghost websockets), export/report/schedule routes + projections/exporters + scheduler/reports backends, and deprecated production_dashboard.py removed (-18,865 lines, no schema change). This doc did not describe the removed surfaces; no semantic change required. -->

<!-- 2026-06-06: Wave 6 — 13 verified-dead tables dropped (migration 101). contract-atlas _source_tables() set + scoped-agent edge label no longer name the dropped capability_center_records/workflow_agent_skill_mappings/agent_result_records; surface source_tables lists updated. No claim-boundary change. -->

<!-- reviewed: 2026-06-06, WO-C orphan rot sweep. core/module_contracts.py: removed dead test file reference (test_career_ops_capability_agent_github.py, deleted) from validation_tests in 3 module contracts (capability_center, scoped_agents, github_repo_intake). Module contract boundaries, owned_tables, and maturity levels unchanged. No semantic change required. -->

<!-- Last reviewed 2026-06-07 — WO-F prd_* cluster drop (migration 103): migration 103 drops the entire prd_* cluster (prd_documents, prd_plans, prd_tasks, prd_sessions, prd_handoffs, session_tasks, prd_version_records, prd_amendment_records, prd_route_reconciliation_records) and the views vw_prd_progress and vw_task_details. AD-10 decision: business_projects IS what PRD was. All prd_* callers removed from studio_db.py, prd_authority.py (deleted), routes/prd.py (deleted), analytics_ingestion.py, module_contracts.py, dashboard_freshness.py, contract_atlas.py, contract_registry.py, project_intelligence.py, shared_intelligence.py, resume_from_handoff.py, and migrate_prd_schema.py (deleted). -->

<!-- Last reviewed 2026-06-08 — WO-Y findings event-spine: contract_atlas.py _source_tables() updated — findings and sec_sarif_findings replaced with security_events and findings_current_status; production_readiness_findings removed (retired in migration 112). The findings cluster (findings, sec_sarif_findings, sec_cve_matches, sec_manual_reviews) is now the security_events spine + findings_current_status read-model. No claim-boundary or surface ownership change. -->

<!-- Last reviewed 2026-06-10 — WO-DEBT-H (chore/wo-debt-h-hygiene): added repo_structure_navigation domain to contract_registry.py CONTRACT_DOMAINS tuple. Domain watches packs.yaml and canonical/skills/ and requires STRUCTURE.md to be updated in any changeset touching pack definitions. No change to contract schema, verification logic, or existing domain boundaries. -->

<!-- Last reviewed 2026-06-27 — Wave 1 substrate drop (migration 130): removed artifact_records from telemetry module owned_tables in core/module_contracts.py (table dropped; 0 rows, no production writer). Removed artifact_records from expert_workflows.py AUTHORITY_WRITE_TARGETS and from platform_hardening.py normalization_targets. Removed artifact_records/authority_projection_records from scoped_agents.py result_normalization_targets. No claim-boundary change — artifact_records was aspirational telemetry never populated in production. -->

<!-- Last reviewed 2026-06-11 — WO-SKILL-COUPLING: added three deterministic engine→skill surface coupling domains. (1) work_orders_engine_skill_surface: core/work_orders/** changes require canonical/skills/ds-workorder/SKILL.md in the same changeset. (2) projects_engine_skill_surface: core/projects/** changes require canonical/skills/ds-project/SKILL.md. (3) milestones_engine_skill_surface: core/milestones/** changes require canonical/skills/ds-milestone/SKILL.md. Domain count: 15 → 18. The coupling was previously implicit — Phase 18 WOs frequently changed engine behavior without flagging the AI-facing skill contract as needing review. These domains make the coupling enforced at the pre-push gate level. All three are release_blocking. -->

<!-- reviewed 2026-06-26: migration 128 dead-tables removal — no content changes required -->

<!-- Last reviewed 2026-06-27 — Wave 2 substrate realignment (migration 131, worktree-agent-a910d590fedb5c672): migration 131 retires 24 dormant feature tables (writers existed but no live entry point ever invoked them). core/shared_intelligence/contract_atlas.py: the adapter_usage_accounting block no longer emits a task_attribution key (task_attribution_records dropped); the task_attribution_model / github_repo_intake / platform-hardening atlas sections now reflect retired source tables. projections/api/routes/shared_intelligence.py: the dormant shared-intelligence write routes (capability/policy still live) no longer back adapter_result_records, shared_context_packets, learning_event_records, hardening_candidate_records, model_provider_profiles, artifact_authority_records, skill_evaluation_runs, connector_ingestion_runs, github_repo_evaluations/adoption_decisions, task_attribution_records — all dropped. No claim/authority-boundary change: these tables were aspirational, never populated in production. -->

<!-- Last reviewed 2026-06-28 — Batch 1 canonical-first migration (migration 133, worktree-agent-a5a922af244c65bd7): drops compliance_review_flags, release_readiness_records, policy_decision_records, guard_events (all DEAD — no live production writer reachable). contract_atlas.py: commented out release_readiness_records and policy_decision_records from _source_tables() — they no longer exist post-migration 133. Atlas sections for security/production-readiness now reflect these tables as retired. -->

<!-- Last reviewed 2026-07-04 — migration 139 (WO-AI-SPINE, AD-5): core/module_contracts.py telemetry module owned_tables list updated — outcome_records removed (dropped migration 139; 0/2/0 production rows across decision_records/outcome_records/dashboard_attention_items; their writers in core/telemetry/emitters.py already dual-wrote execution_events, so the per-type tables were pure duplication). No contract-atlas claim, authority boundary, or public-export shape change: this is a source-table-list correction, not a new capability. -->

<!-- Last reviewed 2026-07-04 — migration 140 (WO dff23cb0-950f-4607-bb30-e1a353a6f8ba): contract_atlas.py's _source_tables() no longer adds findings_current_status (dropped migration 140 — pure derived state, FindingsProjection.fold_spine() upsert over security_events, 15 rows); security_events remains. DASHBOARD_MODULES' security_analytics entry (core/telemetry/execution_spine.py) drops findings_current_status from owns_tables/source_tables, keeping security_events — the "table:security_analytics reads_source_table table:security_events" confirmed-dependency-graph edge is unchanged, the "table:findings_current_status" edge is gone. No contract-atlas claim, authority boundary, or public-export shape change: security findings are still fully queryable, now derived from security_events at read time (core/findings/current_status.py) instead of a stored projection. -->


<!-- Reviewed 2026-07-05 — WO 6d978483 (PEP 585/604 modernization [2/2]): source files in this domain received mechanical type-annotation modernization only (PEP 585 builtin generics, PEP 604 unions, datetime.UTC) via ruff UP safe autofixes. No contract, behavior, schema, routing, API-shape, or CLI-surface change — reviewed, no doc content change needed. -->

<!-- Last reviewed 2026-07-15 — core/shared_intelligence/* + core/installed_runtime.py: migration 147 (WO-SCHEMALEAN) dropped capability_route_records (dead persist=False writer) and removed record_capability_route, capability_route_summary, the GET /capability-routes route+surface, and the installed_adapter_router read model's capability_routes section. The recommendation preview (persist=False) is kept. Contract atlas surface: the capability-routes read surface is removed; no other contract shape changed. -->

<!-- Last reviewed 2026-09-22 — three skill-surface domains widened, no new domains and no boundary change (same class as the 2026-05-29 sqlite_bootstrap widening): projects_engine_skill_surface, milestones_engine_skill_surface and work_orders_engine_skill_surface previously matched only `core/<x>/**`, so the CLI half of each surface was uncovered. An agent calls the CLI, not the engine, so a new command could ship with its skill never mentioning it and this gate stay silent — which is how `ds project onboard` nearly merged undocumented. Added `interfaces/cli/commands/project.py`, `interfaces/cli/commands/milestone.py` and the glob `interfaces/cli/commands/work_order*.py` (a glob because that CLI is five sibling modules; same precedent as `shared_intelligence_adapters`' `adapter_*.py`). Measured over 200 commits before widening: those modules changed 23 times, 7 without touching the matching skill, so this fires on roughly 3.5% of commits. Domain count unchanged; contract shapes, release-blocking status and required_doc_refs unchanged. -->

<!-- Last reviewed 2026-09-22 - milestones_engine_skill_surface repointed, no domain added or removed and no boundary change: its contract_refs and required_doc_refs moved from canonical/skills/ds-milestone/SKILL.md to canonical/rules.yml because that pack was deleted. The pack was narration, not a capability - all four of its operations were already `ds milestone create|list|status|close`, and its own SKILL.md opened with "Not a CLI command" while telling the model to call core.milestones.* directly. It had drifted from the engine it described: it documents failure keys `design_audit_required` and `security_audit_required`, and close.py has never emitted either - every failure it produces is an English sentence. The coupling this domain guards is unchanged and still real (an engine change must land against the agent-facing statement of what a milestone close refuses); only the statement's location moved, from a SKILL.md to seven entries in the rule registry, four carrying enforced_by and three declared unenforced with reasons. source_patterns, release_blocking status and domain count are all unchanged. The sibling domains projects_engine_skill_surface and work_orders_engine_skill_surface still point at their packs and are untouched here. -->

<!-- Last reviewed 2026-09-22 - projects_engine_skill_surface repointed, no domain added or removed and no boundary change: its contract_refs and required_doc_refs moved from canonical/skills/ds-project/SKILL.md to canonical/rules.yml because that pack was dissolved. Every operation it narrated was already a command - `ds project list|set-active|deactivate|delete|register|state`, `ds design-brief show|create|lock|update`, and the three brownfield doors added in #785 - so what remained was an interview: how to ask, what not to write down, when to stop. That moved to the registry as eight rules (one enforced: a cascade delete previews its dependents; seven guidance). The coupling this domain guards is unchanged and still real - a projects-engine change must land against the agent-facing statement of how projects behave - and that statement is now the rules. source_patterns, release_blocking status and domain count are all unchanged. The sibling domain milestones_engine_skill_surface was repointed the same way when ds-milestone went; work_orders_engine_skill_surface still points at its pack. -->
<!-- Last reviewed 2026-09-22 - work_orders_engine_skill_surface repointed, no domain added or removed and no boundary change: its contract_refs (six skill files) and required_doc_refs moved to canonical/rules.yml because the ds-workorder pack was dissolved, the last of the three lifecycle packs. Every one of its five modes was narration over a command that already existed - `ds work-order start|close|block|task-done|tasks` - and TEN of its twenty numbered rules were already registry entries under other names: "read functions before you write", "present returned dicts" and "errors are operator-visible" are surfaced-state-is-what-the-call-returned; "mutations require explicit user confirmation" is a-destructive-action-needs-an-unambiguous-yes; the attribution guard is an-ambiguous-reference-stops-and-asks plus work-order-declares-module-boundary; the separate-runner instruction is tests-run-by-a-different-agent; the verdict-scope rule is a-verdict-declares-what-it-did-not-execute; carried work is carried-work-is-exempt-by-record-never-by-status. Each was a second copy free to drift, which is the argument for the dissolution stated by the pack itself. Six more statements moved in as rules carrying the tests that enforce them: an unrecognised gate name fails closed, a work order closes only over finished tasks, a task nobody can check cannot be filed, a failed completion is not a completion, a work-order type is refused at the door, and (guidance) a context artifact leads with the prompt chain. Two guarantees moved DOWN rather than sideways: `ds work-order close` now prints the main-CI advisory to stderr itself instead of instructing a model to print it verbatim, and the brief-currency explanation is in the gate's own verdict text, naming the UI types from the set the gate tests. source_patterns, release_blocking status and domain count are all unchanged. All three lifecycle domains - milestones, projects and work orders - now point at the registry; no skill-surface domain names a lifecycle pack, because none exists. -->
<!-- Reviewed 2026-09-23 -- fix/home-means-home: every default Dream Studio home in core/ and interfaces/ now resolves through core.config.paths.home_dir() -- DREAM_STUDIO_HOME, else ~/.dream-studio, not created by resolving -- instead of each module spelling Path.home() / ".dream-studio" itself. With DREAM_STUDIO_HOME unset nothing moves: the default is the same directory. With it set (as `ds --home` sets it) these defaults now follow it: the installed-runtime model the Contract Atlas describes is built from the home in force (core/shared_intelligence/contract_atlas_main.py). The live-authority check and its backup in sqlite_bootstrap deliberately still recognise the operator's real home. No schema, table or command-surface change. -->
<!-- Reviewed 2026-09-23 — chore/run-docs-drift-before-push: core/shared_intelligence/contract_registry_report.py's `_matches` (used by the contract_atlas domain's own source/doc-hit matching, PRIVATE_ARTIFACT_PATTERNS and PUBLICATION_RISK_PATTERNS) now also tries a pattern with its leading "**/" stripped, so a match against a root-level file (fnmatch has no real globstar: "**/*.db" never matched a bare "secrets.db") is no longer missed. Matching-mechanism bug fix only: no domain added or removed, no source_patterns/required_doc_refs/release_blocking change, and no existing claim in this doc described the old (buggy) behavior for this to contradict. -->
<!-- Reviewed 2026-09-26 -- feat/enforce-native-full-port (C11), round-4 fix: touched only because core/shared_intelligence/contract_registry_domains_ops.py (a contract_atlas source_pattern) was edited to add docs/reference/gates.md and docs/operations/lightweight-github-ci-strategy.md to release_publication_gate's contract_refs/required_doc_refs -- a different domain's doc list, following a round-4 review finding that a pr-smoke CI change had gone unnoticed by both docs. No domain added or removed, no contract_atlas source_patterns/required_doc_refs/release_blocking change, no matching-mechanism change. -->
