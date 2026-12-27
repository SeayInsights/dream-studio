# Lightweight GitHub CI Strategy

Dream Studio uses local validation as the heavy release gate and GitHub Actions
as a lightweight remote confidence layer. GitHub workflows should protect PRs
without burning a full matrix on every push.

## Workflow Profiles

| Workflow | Trigger | Purpose | Cost posture |
| --- | --- | --- | --- |
| local gate runner (`canonical/policies/pre-push.yaml`) | explicit invocation | Blocking gates: format, lint baseline, `tests/evals/` suite, pin tests, unit collection, migration-risk, dependency rules, fixture-resurrection, and rubric-immutability. Runs a subset of tests; local green does not establish CI green. | Local gate |
| `.github/workflows/ci.yml` (pr-smoke) | pull request, manual | **3-platform matrix** (ubuntu-latest, macos-latest, windows-latest): runs `tests/evals`, the rule-enforcement gate test and the security-scan test, and (ubuntu only, advisory) `pip-audit` of the pinned requirements. `fail-fast: false` — all platforms run to completion even if one fails. The matrix watch on these 3 jobs is the sole merge authorization. | Required remote confidence |
| `.github/workflows/rust.yml` | pull request touching `rust/**` or migrations, manual | Builds and tests the Rust crates. | Path-gated |
| `.github/workflows/release.yml` | manual | Generates release notes from conventional commits, bumps the semver version, and opens a release PR. | Release-only |

The required branch-protection check is `pr-smoke` (3 platforms). The release workflow is
manual and the Rust workflow runs only when a PR touches its paths.

**The 3-platform PR Smoke is the load-bearing gate.** It runs on `pull_request` against
main — meaning it runs only on the PR branch, not after merge. If you merge before
`pr-smoke` completes on all 3 platforms, you have committed code that has never been
tested on macOS or Windows in this CI cycle.

## Local Gate Reality

The local gate runs a subset:

```text
py -m core.gates.pre_push (canonical/policies/pre-push.yaml):
  - format-check    (black --check)
  - lint-check      (lint_baseline.py)
  - test-suite      (tests/evals/ ONLY — subset to stay OOM-safe on Windows)
  - migration-risk  (schema-authority file change escalation)
```

The full test suite (`tests/unit`) runs locally on Windows in **~35 minutes**:
6,044 passed, 25 failed, 35m33s, measured 2026-09-21. It does not OOM.

The cost of the wrong number was not the number. A suite believed impossible to
run locally is a suite nobody runs: the repo's own history records a commit
titled "the five things the first full suite run in months found". At 35 minutes
it can run before a push, which is the whole argument the runtime/subset gap
below is making.
`py interfaces/cli/ci_gate.py` is the single local entry point for comprehensive parity
evidence (runs the full `tests/` suite and the pip-audit security check); on
Windows the suite alone takes about 35 minutes.

**Local-green ≠ CI-green** — not because of subtle cross-platform SQLite quirks (though
those exist), but because the local gate executes a subset of the test suite. Merge
authorization must come from the remote 3-platform matrix, not from local gate results.

## Local Parity

The local heavy gate remains:

```powershell
python scripts/runtime_state_hash_guard.py --label local_release_gate -- python interfaces/cli/ci_gate.py
```

That gate runs the full test suite and the dependency audit. It should be run
before release closure, publication, merge approval, or any operator decision
that needs full confidence.

## Branch And Merge Policy

- Work happens on a branch or PR, not direct-to-main.
- `main` is the default target branch.
- PR smoke must pass unless GitHub Actions is unavailable or disabled.
- A passing local heavy gate is required for release readiness.
- Full GitHub CI can be run manually when the operator wants remote parity
  evidence, but it is not burned on every push.
- Deployment, tag creation, publishing, and merge remain explicit
  operator-approved actions.

### The Universal Merge Sequence

Every PR, no exceptions:

```powershell
gh pr ready <N>
gh pr checks <N> --watch   # wait — do NOT skip this step
gh pr merge <N> --squash --delete-branch
```

Never chain `gh pr ready && gh pr merge`. The chained form skips `pr-smoke`'s
3-platform completion and is the documented cause of multiple post-merge hotfix
cycles in Phase 18.x (migrations 081, 082, and the 18.4.6 near-miss).

The `migration-risk` pre-push gate fires when schema-authority files change
(migrations, sqlite_bootstrap.py, event_store.py) and blocks the push with a
visible matrix-watch reminder. It is an escalation for the highest-risk change
class; the universal matrix-watch rule applies to all PRs regardless of whether
the migration-risk gate fired.

If GitHub Actions is disabled, unaffordable, unavailable, or blocked by account
limits, development is not blocked. The release gate should record the remote
confidence gap, rely on local release-gate evidence for continued development,
and require manual operator review before merge/release approval.

## Authority

The CI/CD release policy is evaluated by `core.release.github_pr_cicd_gate`.
GitHub is not Dream Studio authority.

<!-- Reviewed 2026-08-19 — WO-CI-COMPLETENESS (04953426, Adversarial Verification Integrity): the runtime/subset gap is now self-checking and visible. New blocking pre-push gate `test-list-completeness` (core/gates/test_list_completeness.py) validates every test path named in the pin-tests manifest and the pr-smoke focused list EXISTS — a deleted/renamed listed file is a dead guard and blocks push — and prints how many tests/unit files run only post-merge (full-ci, ubuntu-only), so silent truncation is at least visible at every push. The all_tests_pass close gate's legacy Path B (test-results.md containing the string "PASSED" — hand-writable, never freshness-checked) is RETIRED: with no executable TEST-CHECKs the gate reports UNVERIFIED explicitly and names the remediation (register a TEST-CHECK AC or attest). Close output additionally surfaces every originating-symptom SQL-CHECK verbatim with its live result and a trivially_true flag for FROM-less SQL (symptom_checks in the close result). -->
