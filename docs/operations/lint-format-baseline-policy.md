# Lint And Format Baseline Policy

Status: active release-gate policy

**2026-09-23:** the "Focused smoke tests" step is gone from `.github/workflows/ci.yml`. Its sixteen files -- every one this page records as added to the focused smoke suite below -- are now `ALWAYS_RUN` in `interfaces/cli/impact_tests_gate.py`, and the impact step runs them on every PR across all three matrix platforms alongside the tests the change set reaches and the sweep class. One place decides what pr-smoke runs; the entries below are history. The pr-smoke job budget went from 15 to 30 minutes: the impact step measured 12m05s on Windows for a 127-file selection, and the 15-minute budget cancelled that leg after the step had passed. No change to the flake8 baseline or to what the format and lint checks decide.

**2026-09-22:** the baseline was re-derived from a clean flake8 run and dropped from **335 entries to 186**. 149 of the removed entries were amnesty for findings that no longer existed — debt already paid that nobody had claimed. That slack mattered: a baseline compares by file, rule code and message, so a vacated slot can be reoccupied by a genuine regression and the gate still reports `pass`. The same change removed 33 live findings (a function with no callers anywhere in the tree and the import it stranded, 9 unused imports, 18 unused locals, a shadowing re-import, two name-bound lambdas, a bare `except:`, and a comma import), leaving 186 baselined against 186 current. **What remains is cosmetic and is tracked, not hidden:** E402 (114), F541 (32), E203 (24), E741 (16). E203 is a known black disagreement rather than a defect.

Standing rule from this change: prefer shrinking the baseline over adding to it. An entry is a record that a finding was accepted, and an entry for a finding that no longer exists is a record of nothing.

**2026-06-12 (WO b1961e3e):** `tests/unit/test_gate_fixture_resurrection.py` added to the focused smoke suite in `.github/workflows/ci.yml`. The dead-table resurrection guard is now verified on every PR across all three matrix platforms.

**2026-06-10 (WO-CONSTITUTION-GATES):** `tests/unit/test_release_gates_dependency_rules.py` added to the focused smoke suite in `.github/workflows/ci.yml`.

Dream Studio uses formatting and linting as release signals without confusing historical style debt with new release regressions.

## Formatting

Black is the formatter of record for Python code. After the repo-wide cleanup, `python -m black --check .` is blocking in the release gate.

Formatting changes must be mechanical. They should be committed separately from semantic fixes.

## Lint Baseline

Flake8 remains a correctness and style signal, but existing repo-wide debt is tracked in:

```text
runtime/config/release-gates/flake8-baseline.txt
```

The baseline stores normalized flake8 findings for known historical debt. The gate compares current findings against that baseline by file, rule code, and message so line-number movement from formatting does not automatically create false positives.

Phase 18.1.14b enterprise bring-back (2026-05-25): ported code from the enterprise repo (`core/org_intelligence/`, `projections/ml/`) introduced F401 unused-import findings that were present in the source code as-is. These were added to the baseline as tracked debt rather than being removed from the ported code, which preserves fidelity with the original implementation. The two stub entries (`core/org_intelligence.py`, `projections/ml.py`) were removed from the baseline since those files no longer exist.

## Single source (R4)

The linter/format pin has **exactly one definition** — no duplicate to drift out of sync:

- **Lint pin:** `runtime/config/release-gates/flake8-baseline.txt` is the sole baseline,
  read by `interfaces/cli/lint_baseline.py check`.
- **Format pin:** `[tool.black]` in `pyproject.toml` is the sole Black config, read by
  `python -m black --check .`.

`tests/unit/test_security_baseline.py::test_scheduled_scan_and_single_source_config` fails
if a second baseline pin appears or a surface stops reading the single source. (The
pre-push test-subset vs CI-full-suite difference is a deliberate performance tradeoff and
is out of scope here — see `docs/operations/lightweight-github-ci-strategy.md`.)

### One home per check (2026-09-21)

**Format and lint now run in the pre-push gate only.** They previously ran there *and* in
the `pr-smoke` matrix *and* in `full-ci` — three runs of the same deterministic check for
one answer, and two of those three learn the answer too late to be useful:

| surface | when it ran | what it cost |
|---|---|---|
| local gate runner (`format-check`, `lint-check`) | when invoked | seconds, locally, where the fix is |
| `pr-smoke` (`.github/workflows/ci.yml`) | after the push | a full 3-platform round trip to say "run `black .`" |
| `full-ci` (`interfaces/cli/ci_gate.py`) | **post-merge** | a formatting failure discovered once it is already on `main` |

A deterministic check that a machine can run locally belongs where the author is, not on
three machines afterwards. The single-source pins above are unchanged and are what makes
this safe: every surface that *does* run these checks reads the same two files, so moving
where a check runs cannot change what it decides.

This is the same reasoning as the pre-push/CI split in
`docs/operations/lightweight-github-ci-strategy.md` — that document governs which *test*
surface runs where; this section governs format and lint, which are not tests and are fully
decidable before a push.

## Blocking Rules

The release gate blocks:

- new flake8 findings that are not in the committed baseline;
- increased counts for a baseline finding identity;
- Black formatting drift;
- failing tests;
- dependency audit failures;
- correctness, security, route, SQLite, live-state, or release-policy failures.

The release gate does not block:

- unchanged flake8 findings already recorded in the baseline;
- resolved baseline findings, which are reported as debt reduction;
- historical lint debt that has not worsened.
- adapter scratch/worktree/session folders such as `.claude`, `.codex`,
  `.adapter-scratch`, and `.ai-scratch`, which are runtime artifacts and not
  product source.
- unavailable or disabled GitHub Actions for ordinary development, provided
  the remote-confidence gap is recorded and local release-gate evidence remains
  available before merge/release approval.
- accepted dev-only transitive CVEs explicitly suppressed in the security gate's
  `pip-audit` ignore list (`_ACCEPTED_DEV_CVES` in `interfaces/cli/ci_gate.py`,
  mirrored in the PR-smoke scan in `.github/workflows/ci.yml`). These reach the
  repo only through a dev tool (`semgrep`) whose hard version pins cannot be
  floored past the fix without breaking the install; they are not production
  dependencies. Each suppressed CVE is enumerated with its fix version and
  source, and the list is revisited when the pinning dev tool relaxes. A
  production-dependency CVE is never suppressed — it blocks.

## Runtime State Isolation

Local `ci_gate.py` is allowed to execute heavy validation, but its subprocesses
must not write to the active installed Dream Studio state. Non-test checks run
with an explicit temporary `DREAM_STUDIO_HOME` and `DREAM_STUDIO_DB_PATH`.
The pytest subprocess uses an isolated `HOME`, `USERPROFILE`, and
`DREAM_STUDIO_DB_PATH` while leaving `DREAM_STUDIO_HOME` unset so per-test
fixtures can redirect runtime state safely. The live SQLite hash guard remains
the proof that release-gate validation did not mutate the active installed DB.

## GitHub Actions Cost Boundary

GitHub Actions should stay lightweight by default:

- `.github/workflows/ci.yml` runs PR smoke only.
- `.github/workflows/rust.yml` runs only when a PR touches the Rust crates or the
  migrations.
- `.github/workflows/release.yml` runs manually to cut a release PR.
- local `ci_gate.py` remains the heavy release gate.

Do not add full matrix runs to every push unless a future operator-approved
budget and release policy change explicitly makes that cost acceptable.

## Baseline Regeneration

Regenerate the baseline only after evidence shows the current findings are inherited debt, not new regressions:

```powershell
python interfaces/cli/lint_baseline.py write-baseline
```

Baseline updates should be reviewed like product changes. They must not hide real correctness failures.

Adapter scratch exclusions must stay narrow. They may keep local Claude/Codex
worktrees, sessions, and temporary runtime files out of the lint gate, but they
must not exclude active source directories, tests, public docs, or templates
that are intentionally tracked.

Repo publication readiness changes are release-gate relevant. If code changes
affect publication checks, privacy scans, sanitized export behavior, Git history
path classification, README/PRD alignment, or Apache-2.0 references, the same
change set must run `python interfaces\cli\repo_publication_readiness.py
--strict`, refresh the public publication evidence when intentional, and keep
private operational history out of tracked source.

<!-- Last reviewed 2026-06-07 — WO-H hygiene & gate bookkeeping: flake8-baseline regenerated (702 → 531 entries, 171 dead entries removed after WO-C/D/F deletions). No change to lint policy or publication boundary behavior. -->

## Future Cleanup

Remaining flake8 debt should be paid down in focused follow-up work. Removing or reducing baseline entries is encouraged when safe. Broad semantic lint cleanup remains a separate approval boundary.

## PRD Lifecycle Refresh

PRD lifecycle source or route changes are release-gate relevant when they add
schema or routes. They must keep Black and lint-baseline checks clean and refresh
the PRD lifecycle docs without weakening unrelated release-gate checks.

<!-- Last reviewed 2026-05-20 — public sanitized Contract Atlas export refresh hardened against POSIX absolute paths in core/shared_intelligence/contract_atlas.py; no policy change required here. -->

<!-- Last reviewed 2026-05-22 — TA3 reviewed; no changes required for this doc. -->


<!-- Last reviewed 2026-05-24 — Phase 18.1.13: ds validate and ds doctor --help text updated to explicitly identify each command's health-check plane. README.md health-checks section added. fresh-install-validation.md updated to require both commands. No policy or runtime behavior change in this doc. -->


<!-- Last reviewed 2026-05-27 — Phase 18.1.17: PR Smoke CI expanded to multi-OS matrix (ubuntu-latest, macos-latest, windows-latest). pip-audit dependency vulnerability scan added to PR Smoke. Full CI workflow now also triggers on push to main (not just manual dispatch) and adds pytest-cov coverage gate (fail_under=8%). No policy or publication boundary change in this doc. -->


<!-- Last reviewed 2026-05-27 — Phase 18.1.18: FORCE_JAVASCRIPT_ACTIONS_TO_NODE24=true added to all 4 CI workflows ahead of 2026-06-02 mandatory Node.js 24 transition. INSTALL.md added as standalone installation reference. CHANGELOG updated with Phase 18.1.16-18.1.17 notes. No policy or publication boundary change in this doc. -->

<!-- Last reviewed 2026-05-27 — fix/ci-gate-db-path-collision: ci_gate.py _isolated_test_env() now uses separate mkdtemp calls for HOME and DREAM_STUDIO_DB_PATH so conftest.guard_real_homedir's _db_redirected check returns True and the CI abort guard does not fire on test DB writes. No release gate policy change; this is a CI isolation bug fix only. -->

<!-- Last reviewed 2026-05-28 — fix/linux-ci-failures-batch2: canonical/skills/quality/modes/security/ added to _skip_secret_scan_path() in repo_publication_readiness.py. This directory contains deliberate fake API keys in smoke test documentation, not live credentials. No baseline policy change; this is a precision exclusion for known false-positives in the secret scan gate. -->

<!-- Last reviewed 2026-05-29 — Phase 18.4.6 migration-risk gate: flake8-baseline.txt regenerated to remove stale entries for temp/scratch files that no longer exist (tmp_schema2.py, tmp_schema_check.py, verify_ta0.py, verify_ta0b.py). No policy change; this is routine stale-entry cleanup. The migration-risk pre-push gate (core/gates/migration_risk.py) was added to canonical/workflows/pre-push.yaml in the same commit. The gate fires when SQL migration files or sqlite_bootstrap.py are changed, requires explicit gh pr checks --watch confirmation before merge, and is silent on all other change classes. -->

<!-- Last reviewed 2026-05-29 — O2 (18.4-consolidation-followup-4): contract_registry.py updated to close two docs-drift coverage gaps. No lint/format baseline policy change; this is a coupling-map config addition only. -->

<!-- Last reviewed 2026-05-29 — O1: contract_registry.py narrowed 4 over-broad domains. No lint/format baseline policy change. -->

<!-- reviewed: 2026-05-30, migration 084 (project model unification A2). reg_projects deleted; business_projects is the sole project authority. Session hooks now use marker-based UUID resolution. No semantic changes to this document required. -->

<!-- reviewed: 2026-05-30, brownfield vertical slice migration 085. Stack profile + security_scan_runs. No semantic changes required to this document. -->

<!-- 2026-06-01: security_scan_runs → scan_runs, security_findings → findings, security_scan_deltas → scan_deltas (migration 089); brownfield intake prompt added; proving-index.md added. -->

<!-- 2026-06-05: Phase 18.6.2 reviewed — module_contracts.py removed project_health_scorecards and project_readiness_scorecards from analytics_only read_dependencies (tables dropped in migration 099). No semantic change to this document required. -->

<!-- 2026-06-05: Wave 2 career annihilation — career_ops module, 15 career_* tables (migration 100), ds-career skill pack, /career-ops route, career_ops contract+profile, and career expert workflow removed. capability_center/scoped_agents/github_repo_intake unchanged. Dropped "career/application automation boundaries" and "private career automation boundaries are preserved" from the expert-workflow drift-gate paragraph; removed "Career Ops" from the capability/agent/intake drift-gate paragraph heading and dropped "private career authority" while keeping the "private career data is excluded from public exports" privacy-class assertion. -->

<!-- 2026-06-06: Wave 6 — 13 verified-dead tables dropped (migration 101). no semantic change required. -->

<!-- 2026-06-06: WO-D dead discovery route removal — flake8-baseline.txt cleaned up: removed stale entries for deleted files (discovery_external.py E203, discovery_research.py two F401s), removed now-fixed F401 for typing.Any in discovery_internal.py, updated E402 line number for discovery_internal.py from 138 to 58 after function removals. No policy change; same pattern as 2026-05-29 stale-entry cleanup. -->

<!-- Last reviewed 2026-06-07 — WO-N behavioral eval harness (18.8.3): full-ci.yml updated to add eval harness unit tests step. Step runs tests/evals/behavioral/test_eval_harness.py excluding TestLiveJudge (skipped in CI — requires functional claude -p subprocess). No change to publication boundary, release gate policy, Docker profiles, or privacy classification. CI-only, post-merge, ubuntu-latest. -->

<!-- Last reviewed 2026-06-07 — WO-N2 (fix/wo-n2-deterministic-evals): removed eval harness step from full-ci.yml. No change to publication boundary, release gate policy, Docker profiles, or privacy classification. CI eval step removal is internal-only. -->
<!-- Last reviewed 2026-06-09 — WO-F2 dead-code cleanup: removed 18 stale entries from flake8-baseline.txt for check_old_dbs.py and shared/mcp-integrations/ (already deleted in prior waves). Removed broken agent-browser.md link from verify/SKILL.md. No change to publication boundary, release gate policy, Docker profiles, or privacy classification. Release gate baseline pruned — only removing entries for files that no longer exist. -->

<!-- Last reviewed 2026-06-10 — WO-DEBT-H (chore/wo-debt-h-hygiene): regenerated flake8-baseline.txt from 707 (stale, 126+ entries for deleted files) down to 509 clean entries. No change to baseline policy, publication boundary, privacy classification, Docker profiles, or release gate enforcement logic. Baseline content change only — dead-file violations removed. -->

<!-- Last reviewed 2026-06-11 — WO-FULLCI-RED ci_gate.py truncation fix: ci_gate.py updated to print failing check output to stderr before emitting JSON (avoids truncation in CI logs where the JSON output field is capped). Gate enforcement logic, publication boundary, and policy are unchanged. -->

<!-- Last reviewed 2026-06-12 — WO f0e8f2c0 ci_gate.py failing_tests field: the test check result in the ci_gate.py JSON verdict now includes a failing_tests list (pytest FAILED node IDs when tests fail, empty list when they pass). No change to gate enforcement policy, publication boundary, privacy classification, or Docker profiles. Structured test output is operational diagnostic data, not a public claim. -->

<!-- Last reviewed 2026-06-13 — fix/full-ci-duplicate-test-run: removed duplicate pytest+coverage step from full-ci.yml; ci_gate.py already runs the full test suite internally. Bumped timeout-minutes from 45 to 60 as headroom. No change to publication boundary, privacy classification, or gate enforcement policy. -->

<!-- Last reviewed 2026-06-15 — WO-BLAST-RADIUS-GATE: a new blocking pr-smoke step (`python -m core.gates.blast_radius`) and the `blast-radius` check in ci_gate.py run the nothing-left-hanging detectors at merge time. Adds a blocking gate; no change to the black/flake8 baseline policy itself. -->


<!-- Last reviewed 2026-06-19 — WO-LIVE-DATA-GATE: .github/workflows/ci.yml pr-smoke gains a "Dashboard truth gate" step (`ds doctor dashboard-truth`) — a read-only live-authority invariant check that vacuously passes on the fresh CI DB, so unrelated PRs are unaffected. No release/publication boundary, packaging, or module-profile change. -->


<!-- Last reviewed 2026-06-20 — WO-P20-AGENTS-GEN: interfaces/cli/ci_gate.py adds an "agents-md-fresh" pre-push check (py -m integrations.compiler.agents_md --check) so a stale generated AGENTS.md is flagged. Read-only drift check; no release/publication boundary, packaging, or module-profile change. -->

<!-- Last reviewed 2026-06-24 — chore/docstore-move-files-db (three-store architecture fix): flake8-baseline.txt gains 3 E402 entries for interfaces/cli/migrate_docstore_to_files_db.py (lines 24-26: module-level imports after sys.path.insert — unavoidable pattern for standalone CLI migration scripts, consistent with migrate_files_to_sqlite.py and other migration utilities). No change to lint policy, publication boundary, packaging, docker module profiles, or privacy classification. The three new baseline entries represent known unavoidable debt (path manipulation before imports is standard practice for CLI scripts that cannot be imported as packages). -->

<!-- reviewed 2026-06-26: migration 128 dead-tables removal — no content changes required -->

<!-- Last reviewed 2026-06-27 — Wave 2 substrate realignment (migration 131, worktree-agent-a910d590fedb5c672): flake8-baseline.txt regenerated for Wave 2: net entry count 332 → 330 (two F821 'undefined name emit_route_decision' entries in test_telemetry_emitter_integration.py resolved when that retired-function test was deleted). No lint-policy, publication-boundary, packaging, docker-module-profile, or privacy-classification change. -->

<!-- Reviewed 2026-07-05 — WO 6d978483 (PEP 585/604 modernization [2/2]): source files in this domain received mechanical type-annotation modernization only (PEP 585 builtin generics, PEP 604 unions, datetime.UTC) via ruff UP safe autofixes. No contract, behavior, schema, routing, API-shape, or CLI-surface change — reviewed, no doc content change needed. -->

<!-- Reviewed 2026-09-03 — WO 789df02b / f1290b5c (fix/skill-propagation-and-paths): .github/workflows/ci.yml pr-smoke adds two files to the existing "Focused smoke tests" pytest list — tests/unit/test_skill_module_paths_resolve.py and tests/unit/test_ds_update_skill_drift.py — so a skill reference that no install can resolve, and a skill change that would never reach an install, both fail on all three platforms at PR time rather than post-merge. Purely additive test registration: no new CI step, no release-gate policy, publication-boundary, packaging, module-profile, or black/flake8 baseline change. Reviewed, no doc-content change needed. -->
<!-- Reviewed 2026-09-21 — WO e56cb5ee (fix/hooks-store-alias-and-duplicate-hooks): .github/workflows/ci.yml pr-smoke gains one Windows-only step, "Stock Windows Store-alias state". It shadows bare `python` with a stub that exits 9009 — the Microsoft Store App Execution Alias, which is the out-of-the-box state setup-python hides on a runner — and reruns the two hook-interpreter test files against it, using the absolute interpreter captured before the shadowing. The step refuses to run if the stub is not actually in front of `python`, so it cannot pass vacuously. Test-only and Windows-only: no release-gate policy, publication-boundary, privacy classification, packaging, module-profile, or black/flake8 baseline change. Reviewed, no doc-content change needed. -->
<!-- Reviewed 2026-09-24 — fix/home-means-home: .github/workflows/ci.yml's pr-smoke job timeout-minutes goes from 30 to 45. This branch's 50-file diff to core/config/paths.py (a foundational, widely-imported module) selects 697 dependent test files once the import-graph closure (#805) is counted -- measured locally at 20m02s for the impact step alone, more than double the 30-minute budget (set 2026-09-23, per the note at the top of this doc) was calibrated for. An earlier measurement (44 files -> 286 tests, ~10m48s) predated this branch merging #805 and undercounted by 2.44x; corrected here. No change to the flake8 baseline or to what the format and lint checks decide. -->

<!-- Reviewed 2026-09-24 — fix/home-means-home: .github/workflows/ci.yml pr-smoke job timeout-minutes goes from 45 to 90. The 45 figure (this doc's own entry immediately above) was measured inside the review lane's own Docker container on this machine -- a Linux container despite the host OS being Windows, so it never actually exercised a Windows Python process. Real GH CI at the same 697-test selection: windows-latest's impact step exceeded 43m14s and was still running when the 45-minute job timeout killed it (twice, at two different commits on this branch), while ubuntu-latest/macos-latest finished the identical step in 18-21m in the same runs -- a >=2.07x ratio, consistent with the ~2.8x Windows/other-platform ratio already on record above. 90 gives real margin past a ~57-minute Windows projection. No change to the flake8 baseline or to what the format and lint checks decide. -->

<!-- Reviewed 2026-09-24 — fix/home-means-home: .github/workflows/ci.yml pr-smoke timeout-minutes comment corrected to the real measured Windows numbers (71m51s impact step, 78m18s whole job, ~12 minutes of margin under the 90-minute budget) once the PR that carried the 90-minute bump actually ran on GH CI -- the value itself (90) is unchanged, only the projection it was justified by (a ~57-minute estimate) is replaced with what was actually measured. No change to the flake8 baseline or to what the format and lint checks decide. -->

<!-- Reviewed 2026-09-26 — feat/create-security-pack (pack-split campaign, security merge): core/release/repo_publication_readiness.py's `_skip_secret_scan_path()` exemption for the security skill's deliberate fake-credential rule triggers was repointed from `canonical/skills/quality/modes/security/` to `canonical/skills/security/modes/review/`, since quality:security merged into security:review in this PR (same exemption reason as the 2026-05-28 entry above, only the path moved). core/projects/adaptive_routing.py, acquisition.py, and intake.py were also touched (a per-mode pack-lookup fix and two docstring corrections), all inside core/projects/** which this domain's source_patterns also match, but neither carries any lint/format baseline policy change. Reviewed, no doc-content change needed. -->

<!-- Reviewed 2026-09-26 -- feat/gate-import-registry (C12/D18): interfaces/cli/contract_docs_drift_gate.py's main() gained an explicit argv parameter (was silently reading the real sys.argv, safe only because every gate always ran in a fresh subprocess before this change) so it can be called in-process from core/gates/registry.py; behavior is unchanged when invoked the way the manifest already does (no argv). interfaces/cli/lint_baseline.py (also in this domain's source_patterns) was read but not modified -- it already took an explicit argv. No release-gate policy, publication-boundary, privacy classification, packaging, module-profile, or flake8/black baseline change: this is execution-mechanism only (subprocess vs import), not a change to what any gate checks or decides. Reviewed, no doc-content change needed. -->
<!-- Reviewed 2026-09-26 -- feat/fail-open-census (H30): a new file, runtime/config/release-gates/fail-open-baseline.txt, joins this domain's runtime/config/release-gates/** source pattern -- it is a pinned-debt ledger for the new fail-open-census gate, the exact same shape and purpose as the existing flake8-baseline.txt in the same directory (a ratchet baseline, not a policy document). No release-gate POLICY, publication-boundary, privacy classification, packaging, or module-profile change -- this is a new gate's tracked-debt file, not a change to what any existing gate enforces or to how a release is judged. Reviewed, no doc-content change needed. -->
<!-- Reviewed 2026-09-26 -- feat/enforce-native-full-port (C11): touched only because this run edited docs/HOOK_RUNTIME.md and docs/WORKFLOW_RUNTIME.md (a publication-risk source pattern for this domain), documenting on-edit-enforce.py's native port going from scaffold to complete. No release-gate policy, publication-boundary, privacy classification, packaging, or module-profile change -- the edited docs describe an existing blocking hook's internals, carry no secrets, and change no publication decision. Reviewed, no doc-content change needed here. -->
<!-- Reviewed 2026-10-05 -- feat/review-coverage-visibility: runtime/config/release-gates/fail-open-baseline.txt regenerated (py -m core.gates.fail_open_census --write-baseline) after unrelated code landed above the pre-existing interfaces/cli/commands/review.py:585 falsy-return site, shifting it to line 611 -- same site, same kind, count unchanged at 833. The actual change set adds a `ds review --coverage` reporting door and core/gates/review_dimension_coverage.py; neither touches release-gate policy, publication boundary, privacy classification, packaging, or module profiles. Reviewed, no doc-content change needed. -->
