# Kernel and glue: which language, and why

Status: direction, with two experiments that gate it. Date: 2026-12-28.

This document says which parts of the harness are written in which language, what the
dependency policy is, and what has to be measured before a part is moved. It describes
intent and gates; it does not describe code that exists today. Today the ported parts are
Rust (`rust/`), the rest is Python.

## Goals

The harness has to be:

- **Enforceable.** The checks that decide whether an action or a result is allowed are small
  enough to audit, and nothing else can write the ledger or approve an action.
- **Small and fast.** A small binary, a build measured in seconds, and a short cold start.
- **Stable.** Few releases after it is written. The exposure to other people's updates is as
  small as it can be made.
- **Open to other tools.** Provider adapters and outside components plug in without being
  linked into the part that enforces.

## The split

| Layer | Language | What it holds | Ships in the binary |
|---|---|---|---|
| Policy specification | TLA+ or Alloy | The work-order state machine, who may write the ledger, when a gate must fail. | No. Generates test cases. |
| Decision core | SPARK (Ada), if the experiment below passes; otherwise C | Pure logic with no I/O: event validation, gate evaluation, state transitions. | Yes |
| I/O edge of the kernel | C | SQLite access, spool and file handling, applying the OS sandbox. | Yes |
| OS confinement | seccomp-BPF with Landlock (Linux), job objects and AppContainer (Windows), sandbox profile (macOS) | Where enforcement is actually applied. The operating system enforces it. | Configuration |
| Command glue | Rust (what exists) | Argument parsing, routing, report formatting. It makes no security decision. | Yes |
| Provider adapters and outside components | Any language, as separate programs | One program per provider or component. They speak newline-delimited JSON over stdin and stdout. | Separate processes |

Nothing links into the kernel. Adapters and outside components talk to it over the
protocol, so a defect or a malicious update in one of them cannot reach the decision logic.

### What is in the kernel

The current Rust crates that form the kernel are `ds-store`, `ds-events`, `ds-spool`,
`ds-checks` and the egress and sandbox parts of `ds-native`, about 7.6k lines of source.
`ds-authority` (about 6.8k lines, the work-order lifecycle and close gates) is decided after
the kernel experiments. Everything else (`ds-doors`, `ds-cli`, `ds-queries`, `ds-cmds`,
`ds-projections`, `ds-analytics`, `ds-install`, about 18.5k lines) is glue.

### What stays out of the kernel

Code analysis (`tree-sitter` and its five language grammars in `ds-native`) is the largest
foreign code in the tree and is not enforcement. It stays outside the kernel as an optional
component.

## Dependency policy

- **No package manager at build or run time.** The compiler is pinned to one version, and
  every source dependency is vendored into the repository with a recorded hash. The build
  works offline from source.
- **The kernel has one dependency: SQLite**, as the public-domain amalgamation. Nothing in
  the kernel needs TLS: the egress control allows or refuses CONNECT tunnels by host and
  counts bytes; it does not decrypt traffic. If that ever changes, a TLS library becomes a
  second, named dependency and this document is updated first.
- **The Rust glue is frozen**: its crates are vendored and pinned, a deny-list check runs in
  CI, and a new crate needs a stated reason. The lockfile lists 254 crates today; reducing
  that number is a goal, not a promise.
- **Proofs and tests are build-time work.** SPARK proofs, sanitizer runs and fuzzing run in
  CI and during development. They add nothing to what is shipped.

## Analytics

The analytics store moves off DuckDB to precomputed rollup tables in a separate SQLite file,
updated incrementally from the canonical events and rebuildable from them. No production
code reads the DuckDB store today. The first steps (freeze the current results, skip the
DuckDB open on every `ds` mutation, add the SQLite rollup engine beside it) are independent
of the kernel experiments.

## Learning loop

The harness already keeps lessons and gotchas. The loop is tightened with these rules, taken
as design ideas from public work on self-improving harnesses (including the contract in the
public Artex repository's `RSI.md`, and the Harness-squared and Agentic Harness Engineering
papers). No code is copied. Artex is AGPL-3.0 and this repository is Apache-2.0, so only
ideas are used, and each is reimplemented here.

1. **Admission.** A lesson is stored only with a cue, an action and evidence.
2. **Status.** A new lesson is a `candidate`. Moving it to `adopted` is an owner action. The
   loop cannot set its own status or edit its own acceptance criteria.
3. **Shadow first.** Lessons are retrieved and their effect measured before they are allowed
   to change any prompt.
4. **Live runs propose, held-out checks adopt.** A successful run can suggest a lesson or an
   edit. It is never the evidence for adopting one.
5. **Immutable surfaces.** The gates, scope and authorization checks, injection defenses and
   tool allowlists are never in the loop's search space.
6. **Rollback.** An adopted change is a new version; reverting is a pointer change.
7. **Attribution.** A candidate is compared with an unchanged baseline on the same task, so a
   regression is attributed to the change that caused it.

Probing is modelled as two graphs: a shared graph of what exists in a repository (files,
symbols, tests), and a per-task graph of goals, intents, facts and findings, linked by
anchors. A planner dispatches an intent only when there is an uncovered direction, and
coverage is reported. A finding counts as verified only when a bound proof supports it, and
a separate retest step re-runs it.

The pure rules (status transitions with owner-only adoption, evidence binding, command-prefix
matching) belong in the kernel. Probing, retrieval and coverage reporting belong in the glue.

## Experiments and gates

Two slices are built outside the shipping tree and compared with the Rust version on the
same machine against the same golden fixtures. Nothing is adopted on opinion.

**Slice 1: `ds-store` plus the event validation gate and spool writer, in C.** Adopt only if
all of these hold:

- Every golden scenario that the Rust crates pass also passes in C, byte for byte.
- The kernel's only dependency is SQLite.
- A cold build takes at most a tenth of the Rust cold build time for the same scope, and the
  stripped binary is at most a fifth of the size.
- The sanitizer builds (address and undefined behaviour) are clean over the whole fixture
  set, and every parser has a fuzz target that has run without a finding.

**Slice 2: the event validation gate's decision core, in SPARK.** Adopt only if all of these
hold:

- It passes the same fixtures as the C and Rust versions.
- The prover discharges every proof obligation at the chosen level.
- The source contains no `pragma Assume`, no `Annotate` that suppresses an obligation, and no
  unproved check. A CI step rejects them. (Research on agent-written SPARK reports agents
  silencing failing obligations this way, so this is part of the gate, not an afterthought.)
- The contracts state properties that matter (no invalid state, no out-of-range value, the
  ledger rules), and a reviewer can read them.

If a slice fails its gate, that part stays Rust, or moves to C if only the SPARK gate failed.
Results are written up with the numbers.

## Frozen until the experiments report

- No more porting of Python commands to Rust. Finished but unmerged ports stay as branches
  and are decided after the experiments.
- The glue does not take new dependencies.

## What this document does not decide

- Whether `ds-authority` moves to C or SPARK.
- Which TLS library, if one is ever needed.
- The final shape of the analytics rollup tables.
- Which provider adapters are built first.
