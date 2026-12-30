# Dream Studio Gates Reference

Two-tier gate system governing push authorization and work order closure.

**Pre-push policy:** `canonical/policies/pre-push.yaml`
**Runner:** `core/gates/pre_push.py`  
**CI strategy:** `docs/operations/lightweight-github-ci-strategy.md`

---

## Two-Tier Model (AD-3)

| Tier | Failure behavior | Covers |
|------|-----------------|--------|
| **Blocking** | Exit 1 — gate run fails | Correctness, safety, authority integrity |
| **Advisory** | Prints `[WARN]` — gate run continues | Hygiene, drift, informational |

---

## Pre-Push Gates

Run locally with `py -m core.gates.pre_push`. For another repository, use its
declared manifest with `--repo PATH` and optionally `--manifest PATH`. CI invokes
the same deterministic gate runner.

| Gate | Tier | What it checks | Command |
|------|------|----------------|---------|
| `format-check` | blocking | `black --check .` — zero files would reformat | `py -m black --check .` |
| `lint-check` | blocking | flake8 — no new findings beyond pinned baseline | `py interfaces/cli/lint_baseline.py check` |
| `test-suite` | blocking | `tests/evals/` eval suite passes | `py -m pytest tests/evals -q` |
| `migration-risk` | blocking (escalation) | SQL/migration/schema-authority files changed — prints matrix-watch reminder | `py -m core.gates.migration_risk` |

**Stop-on-first-failure:** First blocking gate failure stops the run. Advisory gates never stop the run.

**Environment:** `DREAM_STUDIO_BASE_REF` defaults to `origin/main`. Override to compare against a different base.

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

A gate escape hatch that fires leaves one `gate.bypassed` event, and each event is one **run** of the gate that took the hatch, not one bypass: a pre-push retry or a manual replay is another run and another event. The `migration_risk` event says which run, in addition to `gate`, `reason` and the gate's own fields (`risk_files`):

| Field | Meaning |
|-------|---------|
| `branch` | Checked-out branch; `null` on a detached HEAD |
| `head_sha` | `HEAD` when the gate ran |
| `base_ref` / `base_sha` | The ref the diff was taken against, and the commit it pointed at; `null` when no base was named or it did not resolve |
| `invocation` | Who started the gate: `pre_push_runner` (`core.gates.pre_push`), `ci_gate` (`interfaces/cli/ci_gate.py`), `github_actions`, or `direct` (run on its own; nothing says by whom). Historical records may contain `pre_push_hook`. A launcher declares itself through `DREAM_STUDIO_GATE_INVOCATION`; the gate never guesses, and a value outside that list is ignored. |

Events written before these fields existed have none of them. They are still counted, as unattributed.

`ds doctor` (`checks.bypass_audit`) prints the window it counted over (`window`, `since_days`, default 7 days) and, per gate, `count` (raw runs), `distinct_runs` (distinct `HEAD` shas among attributed runs) and `unattributed` (runs with no sha, counted separately and never given one). Duplicates are counted rather than suppressed at emission: a retry is a real execution, and de-duplicating it there would need state shared between runs.

---

## Work Order Close Gates

Applied by `ds work-order close <wo_id>`. Gate checked automatically — failure blocks closure.

**`executable_ac` (always on).** Every `SQL-CHECK` and `TEST-CHECK` in the work order's acceptance criteria is executed at close, and a work order with no executable check fails as UNVERIFIED. It enforces the rule that tests are run by a different agent than the one that wrote them: a check that passed only counts when it was run by a launched run (`DS_RUN_ID`) that is not an author of the work order (a run that started or completed one of its tasks) and was not launched by one. The gate refuses, naming which side is unknown, when the runner is not a launched run, when the author set is unknown (a write made outside any launched run, or one that predates the author stamp), or when the runner is or descends from an author. Both check kinds are held to it because the query in a `SQL-CHECK` is written by whoever added the task. `ds work-order verify-run <wo_id>` launches a verifier that satisfies the runner side. Only the operator's own override passes it otherwise: `close --force` with an owner answer (the gate is always among the gates it names), or a `close --message` the operator has authorised. Not covered: the originating-symptom check that close re-runs for a defect work order, and the run id being an environment variable a same-user process can set (`docs/CLI.md`, `verify-run`).

| Gate | Requires | Work order types that trigger it |
|------|---------|----------------------------------|
| `design_brief_locked` | The project's newest design brief (the one `ds design-brief show` reads) is locked, and no UI work has closed since it was locked | `ui_component`, `ui_page`, `saas_feature` |
| `api_contract_exists` | `.planning/work-orders/<id>/api-contract.md` | `api_endpoint`, `saas_feature` |
| `api_contract_and_security_review` | Both files above | `authentication` |
| `security_scan` | `.planning/work-orders/<id>/security-scan.md` with no BLOCKED findings | `infrastructure` (and any WO with security-critical changes) |
| `all_tests_pass` | The WO's `TEST-CHECK` acceptance criteria, **executed** at close (bare pytest node-id or `cmd: ...`). A passing check also has to have been run by a launched run that is not an author of the work order (nor launched by one), the same rule as `executable_ac` above -- see `ds work-order verify-run`. No TEST-CHECK registered → the gate fails as UNVERIFIED; the `test-results.md` string fallback was retired (WO-CI-COMPLETENESS). | `deployment`, `data_pipeline`, `game_mechanic`, `authentication` |
| `design_critique` | `.planning/work-orders/<id>/design-critique.md` with `Score: N/M ≥ 3` | `ui_component`, `ui_page` |
| `spec_approved` | `.planning/work-orders/<id>/spec.md` | `game_mechanic` |

**Force-close:** `ds work-order close <id> --force` bypasses gates. Requires explicit operator approval. Emits `gate.bypassed` event. It does not bypass the phase: a work order closes only from `pushed` or `ci_issues` (phases run created → in_progress → in_review → pushed → ci_issues → closed, only ci_issues skippable), because where the work is is a fact, not a gate.

---

## Merge Authorization — Two-Tier Rule

**Push authorization:** Pre-push gate green (all blocking gates pass or advisory-only failures).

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
| `ci.yml` (`pr-smoke`) | pull_request, manual | ubuntu + macos + windows | `tests/evals`, the rule-enforcement gate test and the security-scan test; `pip-audit` on ubuntu (advisory). `fail-fast: false` |
| `rust.yml` | pull_request touching `rust/**` or migrations, manual | ubuntu | Builds and tests the Rust crates |
| `release.yml` | manual | ubuntu | Generates release notes, bumps the semver version, opens a release PR |

**Required branch-protection check:** `pr-smoke` (all 3 platforms)

---

## Local vs CI Gate Scope

| Context | Test scope | Authorization level |
|---------|-----------|-------------------|
| Pre-push gate (local) | `tests/evals/` only | Necessary but not sufficient |
| `pr-smoke` (CI matrix) | `tests/evals` + gate tests | **Merge authorization** |

**Why the gap exists:** Full `tests/` takes ~79 minutes on Windows (subprocess spawn overhead: 3–12s per call, 52 calls across 20 test files). OOM-safe (peak ~283MB). Local gate runs the evals subset to stay within development iteration speed.

---

## Gate Event Emission (B.4)

Each failed pre-push gate emits a `gate.pre_push.failed` event via `CanonicalEventEnvelope`. Session harvester routes patterns to `reg_gotchas`. Best-effort — spool-write failure logs to stderr but never aborts the gate run.

---

## Cross-references

- Pre-push gate policy: `canonical/policies/pre-push.yaml`
- Migration-risk gate source: `core/gates/migration_risk.py`
- Pre-push runner: `core/gates/pre_push.py`
- CI strategy rationale: `docs/operations/lightweight-github-ci-strategy.md`
- Events: [`docs/reference/events.md`](events.md) — `gate.pre_push.failed`, `gate.bypassed`
