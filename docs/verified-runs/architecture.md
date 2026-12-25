# Studio-managed verified runs: architecture

Status: written 2026-12-20 for work order 06e78dfc (milestone 2492d68c); the table "Built so far" was added 2026-12-21. The "Implemented today" and "Planned here" columns below are the state on 2026-12-20, kept as the record of what the work started from.

## Purpose

Dream Studio runs alone, as a provider-neutral verification harness. For a Studio-managed run it starts a provider
(Claude Code, Codex) in a workspace whose mediated tools cannot be used to promote its own change, records what it can observe,
checks the result itself, and alone decides whether the result may reach the target branch. Dream Command is an
optional consumer of the same interface; neither product depends on the other, and the optional agent and skill catalog
is not needed by any component below.

## Flow, from request to promotion decision

1. A caller (the CLI, or an outside app through the versioned interface) sends the user request, acceptance criteria,
   provider and model. Criteria are recorded with the request; what the verdict relies on is the checks the caller
   names, and a run with no check cannot be more than unverified (it is not refused).
2. Dream Studio creates the run's own repository from a recorded base commit, outside the target checkout.
3. A provider adapter starts the provider in that workspace and normalizes its events. Approvals the provider asks for
   are answered by Dream Studio, never by a provider-side hook.
4. When the provider stops, Dream Studio captures the resulting tree hash and commit.
5. Analysis compares the agent's claims with the diff, lists new and changed functions, looks up likely duplicates, and
   requires a behavior contract with tests that map to it and can fail.
6. The check runner executes the declared tests itself in the workspace. A statement by the agent that it tested
   something is a claim, not evidence.
7. The verdict engine issues PASS, FAIL or UNVERIFIED, bound to the tree. Missing required evidence or a failed check
   blocks promotion; an owner-approved exception is a separate recorded record.
8. Promotion is the only code that writes the target ref. It fetches by the tree hash and refuses a tree that differs
   from the one the verdict names.

## Components: implemented and planned

| Component | Implemented today | Planned here | Work order |
|---|---|---|---|
| Isolated workspace | Review lanes run in a Docker container built from a commit with `git archive`, with no network and nothing mounted (`core/gates/lane_sandbox.py`). Not used for provider runs. | A per-run repository the provider cannot use to move the target ref. | ee9f8328 |
| Provider adapters | None. Dream Studio does not start a provider as a supervised run. | One adapter contract, a Claude Code adapter, a Codex adapter. | 77a27fa9, d80625e7 |
| Evidence record | `core/gates/deterministic_evidence.py` computes facts about work-order acceptance criteria. It is not a run record. | One record per run bound to the resulting tree. | 29998cbc |
| Claim and diff analysis | None found for provider runs. | Function-level diff, claims versus diff, duplicates, behavior contract. | d0a24eaf, f4b0cb94, 31e0eacd |
| Check runner | `core/work_orders/verify_executor.py` runs `SQL-CHECK`, `TEST-CHECK` and `API-CHECK` criteria of a work order in the target repository, including a stack-agnostic `cmd:` form. | Run a run's declared checks in the isolated workspace and record command, exit status and output hash. | 0db2a9e5 |
| Verdict | Review verdicts and close gates for work orders (`independent_review`, `all_tests_pass` in the gate table of the global instructions). | PASS, FAIL, UNVERIFIED for a run, bound to a tree. | 0db2a9e5 |
| Promotion control | Work orders close through gates; no component promotes a provider's result. | The only writer of the target ref. | ee9f8328 |
| Admission | One provider hook can deny today: `runtime/hooks/meta/on-edit-enforce.py` returns `permissionDecision: "deny"` for writes to `.planning` on disk (`zero_disk_planning`), with a Rust port under `runtime/hooks/enforce-native`. It is switched off by `DS_ENFORCE=0` or a lower `DS_ENFORCE_TIER`, a setting in the environment of the process being governed. The Stop hook and the other edit checks record observations and do not block. Studio's former `dist/plugin` marketplace artifact has been retired. | Admission that does not depend on a provider hook. | e92de3c6 |
| Interface | `ds mcp serve` exposes a curated slice of the authority over MCP (`docs/contracts/mcp-server-contract.md`). It has no verified-run tools. | `ds verified-run` commands with a versioned contract. | e35ea1de |

The admission row was checked against the hook source (deny site and escape switch) on
2026-12-20 after a delegated inventory. The full hook and former marketplace map is work order ad9e5e37 and the hook-free
admission is work order e92de3c6.

## Built so far

| Component | Module | Proved by |
|---|---|---|
| Isolated workspace and promotion | `core/verified_runs/isolation.py` | `test_verified_run_isolation.py` (a worktree moves the target ref; a clone cannot; promotion refuses a tree other than the verdict's) |
| Provider contract, mediation, Claude Code adapter | `providers/base.py`, `providers/claude_code.py` | `test_verified_run_providers.py` (scripted CLI), `install_checks/test_verified_run_claude_real.py` (real CLI) |
| Evidence record | `evidence.py` | `test_verified_run_evidence.py` |
| Function analysis, claims versus diff | `pyfunctions.py`, `evidence.evaluate_claims` | `test_verified_run_pyfunctions.py` |
| Duplicates and owner approval | `duplicates.py`, `approvals.py` | `test_verified_run_duplicates.py` |
| Checks and verdict | `check_runner.py`, `protected_checks.py`, `verdict.py`, `proc.py` | `test_verified_run_verdict.py`, `test_verified_run_protected_evidence.py`, and `install_checks/test_verified_run_protected_evidence.py` |
| Contracts, mutation, properties | `contract.py`, `mutation.py`, `property_checks.py` | `test_verified_run_contract.py` |
| Retries, caps, spend | `task_loop.py`, `spend.py` | `test_verified_run_task_loop.py` |
| Review view | `review.py` | `test_verified_run_review.py` |
| One managed task | `session.py` | `test_verified_run_end_to_end.py` |
| Interface | `interfaces/cli/commands/verified_run.py` | `test_verified_run_cli.py` |
| Owner commands (approve, promote, marker) | `owner.py`, `marker.py` | `test_verified_run_owner.py` |
| Hook and plugin map | `migration_map.py` | `test_verified_run_migration_map.py` |

Not built: the Codex adapter, a command for the owner's duplicate override (Python API only), research-claim
citations, any language but Python, controlled provider egress, and Studio-owned review and real-run evidence
admission. The managed Claude provider and provider-written checks run in separate contained runtimes without host mounts.
On Windows, the Claude provider runs inside WSL bubblewrap by default with only a staged workspace mounted. This
provider option has a live mount-boundary probe, but no authenticated Linux Claude run yet.
Windows operators use a WSL bubblewrap check backend by default, or select it explicitly with `--check-isolation wsl`. It executes named, generated,
base-implementation, and mutation checks against a read-only staged snapshot without network or Windows mounts. The
Linux distro and test dependencies are trusted prerequisites; a missing boundary or dependency fails verification.

## What each product owns

| Dream Studio | Dream Command |
|---|---|
| Isolation, evidence, checks, verdict, promotion. The only writer of Studio's database. | Starts a run, shows its events, approvals, evidence and verdict, relays the owner's approval answers. Reads and starts runs only through the interface and never writes Studio's database. |

## Decisions this document makes

1. **The run gets its own repository, not a git worktree.** A worktree shares refs and the object store with the
   checkout it came from, so a provider inside it could move the target branch. This is stated from how git works and
   is proved by a test in work order ee9f8328, not assumed.
2. **The final artifact check is not action capture.** Isolation and promotion control make the result safe to judge;
   they do not show what the provider did on the way. The map and the boundary document say which actions are seen.
3. **Provider network access cannot be cut off.** The review-lane sandbox uses `--network none`, which cannot be reused
   for a provider run because the provider must reach its own API. Network containment, if any, is a later design
   decision; until then the run reports network as uncontained. The check runner, which runs tests and not the
   provider, can use the no-network pattern.
4. **Unknown means the more permissive answer for reporting.** A capability marked `unverified` in the capability map
   is reported as a possible coverage gap.

## Open questions

- How to restrict provider network egress to its selected model API without allowing access to host services.
- Whether the interface's approval answer channel is a separate local socket or a CLI call with a token the run's
  environment never receives. The interface contract (work order e35ea1de) decides it.
