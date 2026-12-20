# Dream Studio Gates Reference

Two-tier gate system governing push authorization and work order closure.

**Pre-push workflow:** `canonical/workflows/pre-push.yaml`  
**Runner:** `core/gates/pre_push.py`  
**CI strategy:** `docs/operations/lightweight-github-ci-strategy.md`

---

## Two-Tier Model (AD-3)

| Tier | Failure behavior | Covers |
|------|-----------------|--------|
| **Blocking** | Exit 1 — halts `git push` | Correctness, safety, authority integrity |
| **Advisory** | Prints `[WARN]` — push proceeds | Hygiene, drift, informational |

---

## Pre-Push Gates

Run via `ds workflow run pre-push --non-interactive` (triggered by `hooks/git/pre-push`).  
Local invocation: `py -m core.gates.pre_push`.

| Gate | Tier | What it checks | Command |
|------|------|----------------|---------|
| `format-check` | blocking | `black --check .` — zero files would reformat | `py -m black --check .` |
| `lint-check` | blocking | flake8 — no new findings beyond pinned baseline | `py interfaces/cli/lint_baseline.py check` |
| `skill-sync` | blocking | `_ENFORCEMENT_BLOCK` constant has zero `py -m interfaces.cli.ds` refs | `py -m core.gates.skill_sync_source` |
| `test-suite` | blocking | `tests/evals/` eval suite passes | `py -m pytest tests/evals -q` |
| `docs-drift` | blocking | Changed contract domain's required docs refreshed in the same change set | `py interfaces/cli/contract_docs_drift_gate.py` |
| `migration-risk` | blocking (escalation) | SQL/migration/schema-authority files changed — prints matrix-watch reminder | `py -m core.gates.migration_risk` |

`atlas-leak` (Contract Atlas lifecycle, `contract_atlas_lifecycle_gate.py`) is **CI-only** — it runs blocking in `.github/workflows/ci.yml`'s pr-smoke job, not in pre-push. It was removed from `pre-push.yaml` in the same commit (#752 / db4c23f) that removed `docs-drift`, and is not restored here — see the docs-drift row above for why that gate specifically was worth restoring; the same case has not (yet) been made for atlas-leak.

**Stop-on-first-failure:** First blocking gate failure stops the run. Advisory gates never stop the run.

**Environment:** `DREAM_STUDIO_BASE_REF` defaults to `origin/main`. Override to compare against a different base. `DREAM_STUDIO_CHANGED_FILES` (newline/semicolon/comma-separated paths), if set, bypasses git-based diffing ENTIRELY for `docs-drift` — pre-push pins it empty in the manifest so an unrelated value exported in a developer's own shell cannot silently replace detection.

---

## Migration-Risk Gate

**Applies to** changes in any of these paths on the current branch vs `origin/main`:

```
core/event_store/migrations/     ← SQL migration files
core/config/sqlite_bootstrap.py  ← migration runner + swallow handler
core/event_store/event_store.py  ← Python DDL for canonical_events
core/config/schema_coherence.py  ← aspirational-schema audit
```

**Behavior:**
1. Detects changed files matching risk patterns
2. If matches found AND not running in CI (`GITHUB_ACTIONS != true`):
   - Prints visible warning with matrix-watch instructions
   - Lists all 3 CI platforms: `ubuntu-latest`, `macos-latest`, `windows-latest`
   - Exits 1 (blocks push)

**Bypass:** `MIGRATION_RISK_ACKNOWLEDGED=1 git push`. The variable must equal exactly `1`: `0`, `false`, `yes`, the empty string and anything else is not an acknowledgement, the push stays blocked, and the gate says so. Nothing is recorded for a value that does not acknowledge.  
**CI:** Always returns 0 inside GitHub Actions to avoid false positives in the matrix.

**Why this exists:** Migration files historically pass local tests but fail on macOS/Windows in the remote matrix (Phase 18.x regressions: migrations 081, 082, near-miss 18.4.6).

### Bypass ledger (`gate.bypassed`)

A gate escape hatch that fires leaves one `gate.bypassed` event, and each event is one **run** of the gate that took the hatch, not one bypass: a pre-push retry, a manual replay, or a stacked branch that inherits an earlier `Docs-Reviewed-No-Change` trailer is another run and another event. The `migration_risk` and `docs_drift_reviewed_no_change` events say which run, in addition to `gate`, `reason` and the gate's own fields (`risk_files`, `domains`):

| Field | Meaning |
|-------|---------|
| `branch` | Checked-out branch; `null` on a detached HEAD |
| `head_sha` | `HEAD` when the gate ran |
| `base_ref` / `base_sha` | The ref the diff was taken against, and the commit it pointed at; `null` when no base was named or it did not resolve |
| `trailer_commits` | (`docs_drift_reviewed_no_change` only) shas of the commits in `base_ref..HEAD` whose `Docs-Reviewed-No-Change` trailer cleared a listed domain, oldest first; empty when the domain was cleared by flag or environment variable |
| `invocation` | Who started the gate: `pre_push_hook` (`hooks/git/pre-push`), `pre_push_runner` (`core.gates.pre_push` or `ds workflow run pre-push` without the hook), `ci_gate` (`interfaces/cli/ci_gate.py`), `github_actions`, or `direct` (run on its own; nothing says by whom). A launcher declares itself through `DREAM_STUDIO_GATE_INVOCATION`; the gate never guesses, and a value outside that list is ignored. A git hook installed before this field existed does not declare itself, so its runs read `pre_push_runner` until the hook is reinstalled. |

Events written before these fields existed have none of them. They are still counted, as unattributed.

`ds doctor` (`checks.bypass_audit`) prints the window it counted over (`window`, `since_days`, default 7 days) and, per gate, `count` (raw runs), `distinct_runs` (distinct `HEAD` shas among attributed runs) and `unattributed` (runs with no sha, counted separately and never given one). Duplicates are counted rather than suppressed at emission: a retry is a real execution, and de-duplicating it there would need state shared between runs.

---

## Work Order Close Gates

Applied by `ds work-order close <wo_id>`. Gate checked automatically — failure blocks closure.

| Gate | Requires | Work order types that trigger it |
|------|---------|----------------------------------|
| `design_brief_locked` | The project's newest design brief (the one `ds design-brief show` reads) is locked, and no UI work has closed since it was locked | `ui_component`, `ui_page`, `saas_feature` |
| `api_contract_exists` | `.planning/work-orders/<id>/api-contract.md` | `api_endpoint`, `saas_feature` |
| `api_contract_and_security_review` | Both files above | `authentication` |
| `security_scan` | `.planning/work-orders/<id>/security-scan.md` with no BLOCKED findings | `infrastructure` (and any WO with security-critical changes) |
| `all_tests_pass` | The WO's `TEST-CHECK` acceptance criteria, **executed** at close (bare pytest node-id or `cmd: ...`). No TEST-CHECK registered → the gate fails as UNVERIFIED; the `test-results.md` string fallback was retired (WO-CI-COMPLETENESS). | `deployment`, `data_pipeline`, `game_mechanic`, `authentication` |
| `design_critique` | `.planning/work-orders/<id>/design-critique.md` with `Score: N/M ≥ 3` | `ui_component`, `ui_page` |
| `spec_approved` | `.planning/work-orders/<id>/spec.md` | `game_mechanic` |

**Force-close:** `ds work-order close <id> --force` bypasses gates. Requires explicit operator approval. Emits `gate.bypassed` event. It does not bypass the phase: a work order closes only from `pushed` or `ci_issues` (phases run created → in_progress → in_review → pushed → ci_issues → closed, only ci_issues skippable), because where the work is is a fact, not a gate.

---

## Merge Authorization — Two-Tier Rule

**Push authorization:** Pre-push gate green (all 7 gates pass or advisory-only failures).

**Merge authorization:** ALL THREE matrix platforms green on `pr-smoke`:
- `ubuntu-latest`
- `macos-latest`
- `windows-latest`

**Correct merge sequence — no exceptions:**

```powershell
gh pr ready <N>
gh pr checks <N> --watch   # wait for all 3 platforms — do NOT skip
gh pr merge <N> --squash --delete-branch
```

**Never chain** `gh pr ready && gh pr merge` — that skips the matrix watch and is the documented cause of Phase 18.4.x post-merge hotfixes.

---

## CI Workflows

| Workflow | Trigger | Platforms | Scope |
|----------|---------|-----------|-------|
| `ci.yml` (`pr-smoke`) | pull_request, manual | ubuntu + macos + windows | Docs drift, Contract Atlas, format, lint, focused gate tests, `cargo test` for the native hook crates (`runtime/hooks/{enqueue,enforce}-native`) when a PR's diff touches them. `fail-fast: false` |
| `full-ci.yml` | push to main, manual | ubuntu-only | Full test suite, sharded across runners, plus the remaining release gates and the four real-Docker review-lane sandbox tests (`pytest -m install_check tests/unit/test_lane_sandbox.py`, run in the `gates` job: an `install_check` is not collected by a default run, so they have their own step). Post-merge verification; the `full-ci` job is the one status. |
| `release-validation.yml` | manual or `v*` tag | Release | Release-candidate evidence + release profile tests |
| `validate-skills.yml` | PRs changing `skills/**` | ubuntu | Skill standards validation |

**Required branch-protection check:** `pr-smoke` (all 3 platforms)

---

## Local vs CI Gate Scope

| Context | Test scope | Authorization level |
|---------|-----------|-------------------|
| Pre-push gate (local) | `tests/evals/` only | Necessary but not sufficient |
| `pr-smoke` (CI matrix) | Gate tests + format/lint | **Merge authorization** |
| `full-ci.yml` (CI, post-merge) | Full `tests/` suite | Post-merge verification |

**Why the gap exists:** Full `tests/` takes ~79 minutes on Windows (subprocess spawn overhead: 3–12s per call, 52 calls across 20 test files). OOM-safe (peak ~283MB). Local gate runs the evals subset to stay within development iteration speed.

---

## Gate Event Emission (B.4)

Each failed pre-push gate emits a `gate.pre_push.failed` event via `CanonicalEventEnvelope`. Session harvester routes patterns to `reg_gotchas`. Best-effort — spool-write failure logs to stderr but never aborts the gate run.

---

## Cross-references

- Pre-push workflow definition: `canonical/workflows/pre-push.yaml`
- Migration-risk gate source: `core/gates/migration_risk.py`
- Pre-push runner: `core/gates/pre_push.py`
- CI strategy rationale: `docs/operations/lightweight-github-ci-strategy.md`
- Events: [`docs/reference/events.md`](events.md) — `gate.pre_push.failed`, `gate.bypassed`
- Guardrails (separate from gates): [`docs/reference/guardrails.md`](guardrails.md)
