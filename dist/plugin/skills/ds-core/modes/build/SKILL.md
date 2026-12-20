---
dream_studio:
  skill_id: ds-core
  pack: core
  mode: build
  mode_type: build
  inputs: [task_list, plan_document, current_task_id]
  outputs: [implementation, tests, commit, progress_update]
  capabilities_required: [Read, Write, Edit, Grep, Bash, LSP, Agent]
  model_preference: sonnet
  estimated_duration: 30min-4hrs
  write_posture: independent
  lifecycle: published
---

# Build — Execute With Discipline

## Before you start
Read `gotchas.yml` in this directory before every invocation.
If the docstore has `GOTCHAS.md` or `CONSTITUTION.md` (`ds files read "<name>"`) — read them before starting.

## Pre-flight Intelligence
Before dispatching any task, query the registry for relevant context:
1. **Gotcha check** — Use the maintained Dream Studio gotcha registry if present; otherwise fall back to reading nearby `gotchas.yml` files. Show top 3 recent gotchas as "Pre-flight: 3 recent gotchas for [skill]" — informational only, doesn't block.
2. **Approach history** — Use the maintained Dream Studio approach-history interface if present. If unavailable, continue without history rather than calling retired helper paths.

## Imports
- ../../git.md — commit formatting, diff reading, branch operations
- ../../traceability.md — TR-ID validation and updates
- ../../quality.md — build commands, test execution
- ../../orchestration.md — subagent spawning, model selection, review loops
- ../../format.md — checkpoint format, task progress

## Trigger
`build:`, `execute plan:`, or after `plan` is complete

## Core Principles
- Fresh subagent per task — never inherit session history
- Controller stays lean — delegates heavy lifting, preserves own context
- Two-stage review after each task (spec then quality)
- Pre-inline context — don't make agents Read files, provide full text

## Before Writing Any Code — Leanness Checks (mandatory)
Before writing ANY function, file, or script, validate:
1. **Refactor over new** — is there existing code, a tool, or a method to extend instead of writing new?
2. **Simplest form** — if one line suffices, don't write many; never write a function for what the language/stdlib handles natively.
3. **No duplication** — am I duplicating a process that already exists (an installed tool, the `ds` CLI, a helper)?
4. **Not dead** — am I building on, or validating against, architecture/code that has already been removed?
5. **Efficient + principled** — is this the most efficient approach that still honors these principles?

If any check fails, fix the approach before writing. Over-engineered, duplicated, or dead-targeting code is a defect, not a style preference. Reuse > new; one line > many; native > custom.

## Execution Modes

### Simple mode (≤3 tasks, tightly coupled)
Execute directly in the current session. One task at a time, commit after each.

### Subagent mode (≥4 tasks or independent tasks)
Dispatch fresh subagent per task with isolated context.

**Why subagents:** They get only task-specific state — no session history, no conversation baggage. This preserves your own context for coordination while ensuring each agent stays focused.

## The Process

### Step 0: Load plan and project context

**Pre-flight Gotcha Briefing** — Before loading the plan, surface the 3 most recently added gotchas relevant to this build:
1. Use the maintained gotcha scanner or read nearby `gotchas.yml` files for the skills involved in this plan.
2. Display each gotcha as: `[severity] gotcha-id — title`
3. This is informational only — does not block the build
4. Purpose: recently-added gotchas reflect the latest lessons learned; surfacing them here prevents repeating recent mistakes

If the docstore `GOTCHAS.md` exists, read it now. If the docstore `CONSTITUTION.md` exists, read it now. These contain known failure patterns and architectural decisions that must constrain every task in the build.
Read the plan file ONCE. Extract ALL tasks with full text. Don't re-read the plan per task.

**⛔ STOP gate:** If the project has 5+ files AND the docstore documents `CONSTITUTION.md` or `GOTCHAS.md` are missing — STOP. Run `ds-quality harden` first to create them. A build without a constitution is building blind.

### Step 1: Dependency analysis
**See:** ../../orchestration.md — Dependency analysis for parallel execution

Group tasks into waves based on dependencies. Independent tasks within a wave MAY run as parallel subagents IF they touch different files.

### Step 2: Execute each task

**For each task (subagent mode):**

1. **Dispatch implementer** — Use prompt template below. Provide:
   - Full task text (pasted, not a file path)
   - Scene-setting context (where task fits, dependencies, architecture)
   - Working directory
   - Any decisions made so far

2. **Handle implementer response** — See: ../../orchestration.md — Handling agent responses
   - `DONE` → proceed to review
   - `DONE_WITH_CONCERNS` → read concerns, address if correctness/scope, then review
   - `NEEDS_CONTEXT` → provide missing info, re-dispatch
   - `BLOCKED` → assess and re-dispatch or escalate

3. **Spec compliance review** — See: ../../orchestration.md — Review loop pattern
   - Dispatch reviewer with task spec + implementer report
   - Must pass before code quality review
   - If issues: implementer fixes → re-review → repeat until ✅

4. **Code quality review** — See: ../../orchestration.md — Review loop pattern
   - Dispatch reviewer with diff (base..head SHA) + task summary
   - Only after spec compliance passes
   - If issues: implementer fixes → re-review → repeat until ✅

5. **Commit** — See: ../../git.md — Commit referencing plan task
   - With TR-IDs: `feat(task-3): implement login form [TR-001, TR-002]`
   - Without TR-IDs: `feat(task-3): implement login form`

6. **Update traceability** (conditional) — See: ../../traceability.md — Update TR-ID with commit
   - Check if the docstore `traceability.yaml` exists (`ds files read "traceability.yaml"`)
   - If exists: validate → update commits + status → re-validate
   - If doesn't exist or invalid: skip

7. **Mark complete** — Write proof to disk (task status in plan file or state file). If a maintained runtime persistence interface is available, record the commit SHA through it; otherwise keep the file artifact as proof.

### Step 3: Checkpoint
**See:** ../../format.md — Checkpoint format

After every 3 tasks or 30 minutes (whichever first), output checkpoint with:
- Tasks completed / total
- Any drift from plan
- Blockers or concerns
- Context usage (if growing, consider handoff)

## Model Selection for Subagents

**See:** ../../orchestration.md — Model Selection

Use Haiku for mechanical tasks, Sonnet for integration, Opus for architecture/design/review.

## Compiled Prompt Pattern (preferred when available)

Before spawning implementer agents, use the compiled prompt pipeline if scripts exist:

1. **Generate static context:** use the maintained context compiler if available.
2. **Assemble prompt:** use the maintained prompt assembler if available.
3. Use the assembled output as the agent's prompt

The compiled prompt produces a byte-identical static prefix across all tasks in a wave, enabling Claude prompt cache hits. If either script is unavailable or errors, fall back to the standard template below.

For reviewers: use `--template=reviewer`. For exploration: use `--template=explorer`.

## Implementer Prompt Template

**See:** ../../orchestration.md — Implementer prompt template

Use the standard template with:
- Full task text (pasted, never a file path)
- Scene-setting context
- Expected output format (DONE | DONE_WITH_CONCERNS | BLOCKED | NEEDS_CONTEXT)

## Drift detection
- **Minor drift** (variable name, slight approach change) → note it, continue
- **Major drift** (new dependency, scope change, architecture change) → STOP. "Drift detected: [what and why]. Adjust plan or revert?"

## Phase-locked transitions
Each task only advances after writing proof to disk. If context fills mid-task, the handler can checkpoint state and the next session resumes from the last proven task.

## Next in pipeline
→ `review` (quality check the completed work)

## Anti-patterns

| ❌ Wrong | ✅ Correct |
|---|---|
| Skipping spec compliance ("it compiles, ship it") | Always run spec compliance review before code quality review |
| Committing multiple tasks in one commit | One task = one commit with task ID in message |
| Continuing past major drift without approval | STOP and surface drift: "Drift detected: [what/why]. Adjust or revert?" |
| Giving subagents a file path to read | Paste full text inline in the dispatch prompt |
| Dispatching parallel agents that touch the same file | Check file ownership — shared files require sequential tasks |
| Ignoring subagent escalations or concerns | Read every `done_with_concerns` — address correctness issues before review |
| Skipping spec compliance and jumping to code quality | Spec compliance must pass first — in that order, always |
| Accepting "close enough" on spec compliance | Either it meets the acceptance criterion or it doesn't — no partial credit |
| Starting a build without CONSTITUTION.md on a 5+ file project | Run ds-quality harden first to scaffold project constitution |

## Build durable state adversarially (WO-GRADER-ADVERSARIAL) {#durable-state}

Before implementing anything a read path will trust (markers, token/claim
records, cached rows, version stamps): enumerate the worst reachable states —
crash mid-write, race between writers, version skew, config drift — and write
those tests FIRST, building fakes from the other side's contract. The verify
grader flags durable state shipped without crash/race/skew coverage (rule 7)
and secrets guarded by config signals instead of actual reachability (rule 8);
independent review runs by default at every non-documentation close.

## If it can be computed, compute it {#deterministic-first}

A claim with an exact answer never goes to a judgement call. **A grep is not a drive**
— asserting a symbol appears in a file's source proves the line was typed, not that it
runs; import it and call it. A remembered artifact shape is not a read one — derive the
fixture from a real stored artifact. And a symbol's existence is not its reachability —
search for a reference, don't assume the caller.

Measured on 2026-08-21: verify graders were being asked "do these node ids exist",
"does dist/plugin match canonical", "does the skill text name the check" — each one a
function call. Meanwhile six grader timeouts blocked three finished work orders, because
judgement is unavailable more often than computation is. Verify now computes those facts
and hands them to the graders as ground truth.

**DO** state what is uncomputable as UNKNOWN with its reason. **DON'T** let a computed
layer imply coverage it lacks: execution proves behaviour, and it cannot notice that an
argument is inert, that a comment contradicts the code, or that a test name misdescribes
what its body asserts — four such defects passed a green 26-test suite the day this rule
was written.

## Someone else runs your tests {#separate-test-runner}

The agent that wrote a change does not run its own suite as the evidence it works.
Spawn a runner, hand it the **node ids** — never your conclusion — and treat its
report as the evidence. A green suite you ran yourself is agreement, not proof:
your tests encode your assumptions, so running them confirms the assumption
instead of the behaviour. Measured on 2026-08-20 — fourteen self-run tests passed
against an invented review-verdict shape while the code under them softened every
genuine failure into "re-run verify"; pointing it at a real stored verdict found
three defects in minutes.

Same rule for evals. And where a fixture stands in for a **durable artifact** (a
review verdict, a provenance envelope, an unverified-risk ledger), derive it from a
real stored one and say so in the file — a hand-authored shape tests your memory of
the artifact, not the artifact.

## Answer the falsification questions before you implement {#falsification-first}

The verify stage will enumerate the worst reachable states of your change and
demand a COVERED / PROPOSED / UNVERIFIED classification for each. Front-run it:
before writing durable state a read path will trust, or any code returning a
secret or token, enumerate crash-mid-write, writer races, version skew, partial
failure, malformed input, interrupted IO, reachability-vs-config, and empty-state
— then write those tests FIRST. Scenarios you cannot test become named
UNVERIFIED ledger entries rather than unknowns; error-severity testable ones you
skip come back as gap work orders.
