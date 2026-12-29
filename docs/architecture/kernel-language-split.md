# Kernel and glue: which language, and why

Status: direction, updated 2026-12-29 with the results of the two experiments below. Date: 2026-12-28.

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
| Decision core | SPARK (Ada), pending the linking experiment below; otherwise Rust | Pure logic with no I/O: event validation, gate evaluation, state transitions. | Yes |
| I/O edge of the kernel | Rust (the C slice did not pass its gates) | SQLite access, spool and file handling, applying the OS sandbox. | Yes |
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
- **The kernel's third-party dependencies are a named, small budget.** SQLite is the only
  one that is essential. The Rust scope of the store, event validation and spool uses 83
  distinct third-party crates today (measured in the C experiment below); bringing that down
  is a goal, and a new one needs a stated reason. Nothing in the kernel needs TLS: the egress
  control allows or refuses CONNECT tunnels by host and counts bytes; it does not decrypt
  traffic. If that ever changes, a TLS library becomes a named dependency and this document
  is updated first.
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

If a slice fails its gate, that part stays Rust. Results are below.

## Experiment results (2026-12-29)

Both slices ran on one Windows machine against the same golden fixtures that the Rust crates
pass. The C numbers are the experiment's own and were not re-run by a second party. The SPARK
build, vector replay and proof were re-run independently and reproduced.

### Slice 1: store, validation gate and spool in C: not adopted

| Gate | Result |
|---|---|
| Golden scenarios byte for byte | Pass: 17 of 17 goldens, plus 50 of 50 mirrored unit scenarios |
| Only dependency is SQLite | Pass (SQLite 3.46.0, unmodified) |
| Cold build at most one tenth of Rust | Fail against the Rust libraries (11.1 s against 62.3 s, about one fifth). About one tenth against a linked Rust binary (11.1 s against 120.9 s). |
| Stripped binary at most one fifth of Rust | Fail by 8% with the static C runtime (1.86 MB against 8.59 MB). Pass by 2% with the dynamic runtime (1.69 MB). |
| Sanitizers clean, fuzz target per parser | Address sanitizer clean. Undefined-behaviour sanitizer not available on the machine. Nine fuzz targets for 60 s each, no findings, with a fuzzer that has no coverage feedback. |

Other measurements: an incremental rebuild takes 4.0 s against 16.5 s for the Rust crates
alone; the C scope has one third-party dependency against 83 distinct third-party crates; and
it is 6,168 lines of C against 2,232 lines of Rust, because C reimplements JSON, a JSON Schema
subset, a pattern matcher and the UUID and timestamp grammars that Rust takes from crates. An
allocation-failure sweep found one real defect in the C code (a leak on out-of-memory), which
was fixed. The C code has a Windows layer only.

Decision: the store, event validation and spool stay in Rust. The gate required all
conditions, and three were not met or not measurable. C remains an option for a future
component where build time or dependency count dominates.

### Slice 2: the event validation decision core in SPARK: passes, next step open

- All vectors pass: 122 events, 28 UUIDs, 44,933 timestamps, 12 route cases.
- The prover discharged 339 of 339 checks (59 by flow analysis, 280 by provers), with nothing
  unproved or justified. A proof takes about 48 seconds. Removing one rule from the validation
  loop makes the proof fail, so the proof is not vacuous.
- The escape-hatch check passes: no `pragma Assume` or equivalent. It has ten rules, each
  triggered by its own fixture.
- Cold build 9.9 s, incremental 0.5 to 1.4 s. The test driver is 575 KB stripped; the core's
  compiled code is about 41 to 104 KB.
- Effort: it compiled first time, but about eight extra proof runs of three to five minutes
  each were needed. The source carries 19 loop invariants, 7 loop variants and 10 asserts.
- Limits: the proof starts after the step that turns JSON into the core's records, which is
  not written. The core is stricter than Python for strings over 128 bytes, objects over 16
  keys, ISO week dates and non-ASCII separators. The contracts prove the code does what the
  rules say, not that the rules are right. The validator has no per-route required-keys rule;
  required keys come from the JSON Schema, and the core models the real rules.

### Next experiment

Link the SPARK core into the Rust build through a C ABI on Windows, Linux and macOS, and
measure what it costs to build and to contribute: the Ada toolchain is about 2 GB extracted and
was only tried on Windows. Only after that is it decided whether the SPARK core ships.

## Frozen until the linking experiment reports

- No more porting of Python commands to Rust. Finished but unmerged ports stay as branches
  and are decided after the experiments.
- The glue does not take new dependencies.

## What this document does not decide

- Whether `ds-authority` moves to C or SPARK.
- Which TLS library, if one is ever needed.
- The final shape of the analytics rollup tables.
- Which provider adapters are built first.
