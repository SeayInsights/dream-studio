# Kernel and glue: which language, and why

Status: direction, updated 2026-12-29 with the results of the experiments below, the decision on the SPARK core (work order K1) and the rule that the harness layers are Rust (see "Harness layers are Rust"). Date: 2026-12-28.

This document says which parts of the harness are written in which language, what the
dependency policy is, and what has to be measured before a part is moved. It describes
intent and gates; apart from the dependency policy under "Enforced today", it does not
describe code that exists today. Today the ported parts are Rust (`rust/`), the rest is Python.

**All remaining Python is to be removed, whatever is decided about the SPARK core.** That is the
operator's direction of 2026-12-29. It is a direction, not a state: the Python in the tree today
is still the harness and the reference the Rust parity tests compare against, and nothing in this
document says it is gone.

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
| Policy specification | Quint, or TLA+ with Apalache (a decision record chooses; Alloy was the earlier alternative) | The work-order state machine, who may write the ledger, when a gate must fail. | No. Generates test cases. |
| Decision core | Rust (`ds-events`), with SPARK (Ada) as an optional component: decided 2026-12-29, see "The K1 decision" | Pure logic with no I/O: event validation, gate evaluation, state transitions. | Rust: yes. SPARK: only when built with the `ada` feature of `rust/ds-kernel-spark`; nothing depends on it yet. |
| I/O edge of the kernel | Rust (the C slice did not pass its gates) | SQLite access, spool and file handling, applying the OS sandbox. | Yes |
| OS confinement | seccomp-BPF with Landlock (Linux), job objects and AppContainer (Windows), sandbox profile (macOS) | Where enforcement is actually applied. The operating system enforces it. | Configuration |
| Command glue | Rust (what exists). The commands still in Python are to be ported or removed: all remaining Python goes (direction of 2026-12-29, not done). | Argument parsing, routing, report formatting. It makes no security decision. | Yes |
| Harness layers: tool contracts, rules evaluator, supervisor, enforcement receipts, workflow interpreter | Rust | Pure decision logic (contract checks, rule evaluation) sits with the decision core; process control and event writes sit on the I/O edge; the commands that expose them are glue. See "Harness layers are Rust". | Yes |
| Python (what remains today) | To be removed, whatever is decided about SPARK (direction of 2026-12-29, not done) | The harness, the commands not yet ported, the hooks, and the reference implementation the Rust ports are compared with. | No |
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

## Harness layers are Rust

Operator direction, 2026-12-29: the harness has no Python implementation. A launched run is
governed by Rust code only.

**Scope.** The rule covers the layers that govern a launched run, and nothing wider:

- the tool contracts and their checks at the tool boundary;
- the rules evaluator and the decisions it writes to the event log;
- the supervisor: budgets, the restart policy, stuck-run detection and run isolation;
- the enforcement receipts (the authority a run asked for, what decided, what enforced it and
  what happened);
- the workflow plan format and its interpreter;
- the event-log guarantees these depend on (replay, append-only tables, the causal chain and
  history reads);
- the contained execution of the run itself.

These are new code, not ports of Python commands, so they do not wait for the ports.
They are written in Rust from the start, with no Python implementation of the same check
beside them.

**What stays Python, for now.** Commands and modules that are not yet ported stay Python until
each is ported by the existing parity method (`rust/README.md`) or removed. The pre-push gates,
the CI scripts and the test suite are contributor tooling, not the harness. Whether they too
are converted under the direction that all remaining Python is removed is proposed in
`python-removal-plan.md` (a verdict per gate, for the operator to vet); this document does not
decide it, and until the operator has, they stay Python and a test may drive the Rust binary to
test it. A check that guards a harness rule is itself written in
Rust and is run by the gate manifest, so that no harness rule is enforced only by Python code.

**Containment.** The Rust containment (`contain` in `ds-native`) is the only containment on the
launched-run path and is on by default. Today the Python bounded-run path
(`run_bounded` in `core/verified_runs/proc.py`) uses it only when `DS_NATIVE_CONTAIN=1` and runs
the check itself when the Rust binary is missing. That Python path is removed from the
launched-run path. Until it is, a run that the Rust containment did not contain says so in its
receipt.

**Dependencies.** Nothing about "Dependency policy" and "Admitting a dependency" changes for
these layers: a new third-party crate needs a stated reason and an entry in the allow-list,
and the repository owner approves it. The rules evaluator is chosen by a decision record, not
by this document: a native Rust evaluator, or a Cedar decision program that runs outside the
kernel and speaks the protocol above. The record makes the choice against the measured crate
closure.

## Decision record: all remaining Python is removed (2026-12-29)

**Decision.** Operator direction, 2026-12-29: every piece of Python that remains in the repository
is removed, whatever is decided about the SPARK core. The Rust glue is where the commands go, the
harness layers are Rust from the start ("Harness layers are Rust"), and what has no Rust home
(see the plan) is deleted or re-specified, not kept as Python.

**With K1's result.** K1 is decided (see "The K1 decision"): the SPARK core is adopted as an
optional component. That does not change the direction, because nothing in the shipped binary
links it, and the Python of the component (the escape checker in `kernel/spark`, its tests and the
vectors recorded from Python) is covered by the plan like any other Python: ported to Rust, or
frozen as a fixture.

**What the plan replaces.** This document previously said that the commands still in Python "are to
be ported or removed" and left the order, the tests and the contributor tooling open. The removal
plan, `python-removal-plan.md`, replaces that open end. It is generated from an inventory of every
tracked Python-bearing file (`core/gates/python_inventory.py`, checked by the `python-inventory`
pre-push gate), classifies each file as shipped, tooling or test, names the Rust replacement of each
shipped surface or says `none yet`, gives every Python test file a disposition (port to Rust,
freeze as a golden fixture, or retire with the code it tests), and orders the work with the
freezing of the golden oracle first. It lists what cannot be ported and why.

**What this record does not decide.** The plan is a proposal. The operator vets it before any port
or deletion work order is filed, and its open questions (the gate verdicts, the project-side Python
that the TEST-CHECK executor runs, the HTTP server for the MCP server, where release binaries come
from, how long the launchers keep a Python fallback) stay open until then. Until a piece is
removed it stays Python and stays the reference the Rust parity tests are compared with.

## Dependency policy

- **No package manager at build or run time.** The compiler is pinned to one version, and
  every dependency is pinned in `rust/Cargo.lock` with its checksum. The sources are fetched
  once from that lock, and the kernel crates then build with the network off. Vendoring the
  sources into the repository was measured and rejected for now: see "Vendoring" below.
- **The kernel's third-party dependencies are a named, small budget.** SQLite is the only
  one that is essential. The Rust scope of the store, event validation and spool uses 83
  distinct third-party crates today (measured in the C experiment below); bringing that down
  is a goal, and a new one needs a stated reason. Nothing in the kernel needs TLS: the egress
  control allows or refuses CONNECT tunnels by host and counts bytes; it does not decrypt
  traffic. If that ever changes, a TLS library becomes a named dependency and this document
  is updated first. The list is enforced, not just written: see "Enforced today" below.
- **The Rust glue is pinned by the lock, not by a policy.** Its crates are pinned in
  `rust/Cargo.lock` with their checksums and built with `--locked`; nothing vendors them and no
  check names the crates the glue may use. The allow-list below covers the kernel crates only.
  Reducing the glue's dependencies is a goal, not a promise. The Rust glue is also where the
  remaining Python goes: all remaining Python is to be removed, whatever is decided about the
  SPARK core (direction of 2026-12-29, not done).
- **Proofs and tests are build-time work.** SPARK proofs, sanitizer runs and fuzzing run in
  CI and during development. They add nothing to what is shipped.

### Enforced today

`canonical/policies/kernel-dependencies.yaml` lists, for each of `ds-store`, `ds-events`,
`ds-spool`, `ds-checks` and `ds-native`, every third-party crate it may depend on,
transitively, as `name@version`, and the reason for each direct dependency.
`python -m core.gates.kernel_dependencies` recomputes each crate's closure with
`cargo tree --locked -p <crate> -e normal,build --target <triple>` for each of the three platforms
the Rust workflow builds on (`x86_64-unknown-linux-gnu`, `aarch64-apple-darwin` and
`x86_64-pc-windows-msvc`, the `targets` of the policy) and joins them. It fails, naming the
crate and the dependency, when:

- the closure holds a crate that is not on the crate's list (a dependency was added, or an
  existing one started pulling in something new);
- the list names a crate the closure no longer holds, so the list cannot rot;
- a crate is at a different version from its pin, so `cargo update --precise` is a change to the
  policy file;
- a crate does not come from the crates.io registry (a path or git crate under the name of a
  registry crate), or a crate named like a workspace crate is not the one in `rust/`; the set of
  workspace crates is itself pinned (`workspace_members`), so a new or renamed member, and a
  member named like a registry crate on an allow-list, are policy changes; and each kernel
  crate's `workspace_closure` names every workspace crate it reaches at any depth;
- cargo is told to get crates from somewhere else, or to run something else in place of the
  compiler or linker: a `[source]`, `[patch]`, `paths`, `[registries]`, `[env]` or `[http]` key, a `[build]`
  `rustc`, `rustc-wrapper`, `rustc-workspace-wrapper`, `rustdoc` or `rustflags`, a `[target]`
  `linker`, `runner` or `rustflags`, a `[target.<triple>.<name>]` table (a build-script override), or an `include` in a `.cargo/config` or `.cargo/config.toml`
  of the repository root or of `rust/`; any `[replace]` in `rust/Cargo.toml`; or a `[patch]` there for a crate the
  policy's `patches` does not name. These files are read before cargo runs, so a config that
  breaks cargo is reported as the config;
- a direct dependency has no stated reason or an empty one, or a kernel crate starts depending on
  a workspace crate the policy does not name (it could not link `ds-cli` or `ds-doors` unnoticed);
- a source file of a kernel crate (a build script included) uses, against the `capabilities` of
  the policy, one of `std::fs`, `std::net`,
  `std::process` or `unsafe` that the policy does not declare for that file, or the policy
  declares one the file no longer uses. `std` is read under `std::os::<platform>`, through a
  rename (`use libc as l`, `extern crate libc as l`, `use std::os::unix as u`), a module imported
  on the way (`use std::os; os::unix::fs::x`), a glob (`use std::*`, `use std::os::*`) and a raw
  identifier (`r#fs`). A call into `libc` that forks, opens, connects and the like counts as the
  same capability (`libc::syscall` as all three). Of `windows_sys` only `Win32::Foundation`,
  `Win32::System::Threading`, `Win32::System::JobObjects`,
  `Win32::System::Diagnostics::ToolHelp`, `Win32::Storage::FileSystem` and
  `Win32::Networking::WinSock` may be named, and each of the last five counts as its capability.
  A glob import of `libc` or `windows_sys`, an `extern` block (also `unsafe extern`), inline
  assembly and a `libc` name that the scan neither classifies as a function nor reads as a type
  or a constant (`*_t`, `c_*`, upper case, a short list of structs) are refused, so a function the
  tables do not know cannot pass as a type. Renames are followed to the end of the chain, and a
  name that a `use` or `extern crate` introduces is followed through `crate::`, `self::` and
  module paths in the file that has it (`crate::l::kill`, `ffi::l::kill` after `use libc as l`). A
  module file declared only under `#[cfg(test)]` is not scanned; one that is also declared without
  it is. Code under `#[cfg(test)]`, or any `cfg` that is false
  outside a test (`all(test, ..)`, `not(not(test))`; not `not(test)`, not `any(test, ..)`), is
  dropped by the extent of what it marks: one field, variant, argument, arm or statement up to its
  comma or semicolon, an item up to its closing brace, and a whole module or file for
  `#![cfg(test)]`;
- a kernel file takes source from elsewhere with `#[path = "..."]` (also inside `cfg_attr`) or
  `include!` (also renamed with `use`); it has an `include_str!` or `include_bytes!` whose path is not a string literal
  naming a file inside the crate (relative to the file that has it); or a `Cargo.toml` builds a
  library or binary from a path that, with `..` resolved and `\` read as `/`, is not under `src/`,
  which the scan would not read;
- a file of the egress and sandbox modules of `ds-native` (see below) names a crate outside the
  four it declares, whether as `name::`, `use name`, `use {name}` or `extern crate name`, or a
  source file of `ds-native` is in neither a kernel module nor a glue module of the policy;
- the job `ci_job` of `.github/workflows/rust.yml` (`ds-store`) lacks any of `cargo fetch
  --locked`, then `cargo build --frozen --offline` with `-p` for each kernel crate (`--locked` may
  be there too), and `python -m core.gates.kernel_dependencies`, each as a line of a `run` script
  that is one simple command: not chained, piped, backgrounded or redirected, not inside an `if`,
  `case`, loop, function or here-document, not after `exit`, and with no other word on it (`--help`,
  `--manifest-path`, `--workspace`, `--observed`), and `python` is the bare word. The script of
  the step is that one line and nothing else (comments and blank lines aside; a comment ends at its line, and a backslash at the end of one continues nothing), so no `export`,
  `ulimit`, `alias`, function, `cd`, `source` or `eval` can come before it. A script that has an
  `exit`, `return`, `exec`, `trap` or `set +e` anywhere before the line does not count, whatever
  the construct it is in. The YAML has no key twice, since PyYAML keeps the last, and the job has
  no `container` or `services`. The step has no `if`, no `continue-on-error` that is not
  false, no `shell`, no `timeout-minutes` that is not positive, and no `env` other than
  `FORCE_JAVASCRIPT_ACTIONS_TO_NODE24`; the job and the workflow the same, and neither sets a
  default `shell`. No step of the job writes `$GITHUB_ENV` or `$GITHUB_PATH` or names a cargo
  config file, and `actions/checkout` has no `ref`, `repository` or `path`. Cargo steps run in
  `rust` and the policy check in the repository root. The job `needs` no job that has an `if`.
  It runs on `${{ matrix.os }}` with a matrix that is a literal list, or the one
  `fromJSON(github.event_name == 'pull_request' && '[..]' || '[..]')` expression the workflow
  uses, that has a runner for each shipped target and no `exclude`. The workflow runs on `push`
  and `pull_request`, without `types`, `tags` or `tags-ignore`, with `paths` that cover the policy,
  the gate, the sources it reads, this document, the test, every kernel crate's `Cargo.toml`, the
  workspace manifest and lock, a cargo config file in the repository root or `rust/`, and a
  `rust-toolchain` file (it also lists `**/.cargo/**` and `.cargo/config*`, because whether GitHub's
  filter matches a dot-directory has not been verified). A pull request runs the Linux runner only (the matrix of the workflow
  says so), and a push to `main` runs all three. The message names what is missing: the flag, the
  package, the step or the reason a step does not count.

It runs in the Rust workflow (`.github/workflows/rust.yml`), in the `rust-local` pre-push gate
when Rust files changed, and in `tests/unit/test_kernel_dependency_policy.py`, which also adds a
dependency to a copy of a kernel manifest and requires the check to fail. Dev-dependencies are
test-only and are not counted. The closure is computed for the shipped platforms, not for every
target cargo knows: `--target all` also counted the crates only a WebAssembly target needs.

Closures today, in distinct third-party crates: `ds-store` 32, `ds-events` 75, `ds-spool` 83,
`ds-checks` 102, `ds-native` 53; 107 in all, because `ds-checks` links all of `ds-native`. 110
`name@version` pins in all, because `hashbrown`, `syn` and `windows-sys` are each at two
versions. A test recomputes these figures from the policy.

**What the check does not cover.** The policy says the same, under `not_covered`:

- A cargo feature that is turned on without adding a crate changes what a crate does and not the list.
- The contents of a crate at an admitted name and version: only the checksum in Cargo.lock pins them, and vendoring was rejected.
- A crate that only one shipped target needs is admitted on every shipped target.
- The source scan is syntactic: an effect behind a macro, a re-export or a dependency renamed in Cargo.toml is not seen, so it is necessary and not sufficient.
- The dependency-name scan reads a local module or an enum variant named like a dependency (`crate::libc::x()`, `E::libc::X`) as a use of it. The capability scan does not see an effect reached through a function a module of the crate re-exports from std, libc or windows_sys (`crate::glue::fork()`), or one that is a method of a type outside std::fs, std::net and std::process (`Path::exists`).
- A name that a `use` or `extern crate` introduces is followed in the file that has it, through `crate::`, `self::` and module paths (`crate::l::kill()` and `ffi::l::kill()` after `use libc as l`). In a file without the import the path is not seen, and a local module named like an imported name is read as the import.
- libc is read from the scan's tables, by name: a function the tables classify counts as its capability, and any other lower-case libc name that is not a type (`*_t`, `c_*`, a short list of structs) is refused until it is classified. A libc function reached through a macro or a name the file builds is not seen. Of windows_sys only the modules the scan reads may be named, and the rest are refused. `windows_sys::Win32::Foundation` is allowed whole and counts as no capability, so `DuplicateHandle` (it can hand a handle to another process) is unclassified.
- `#[path]`, `include!` (also renamed with `use`) and an `extern` block are refused where the scan can see them; a macro that expands to one, an `extern "C" fn` the crate defines, and the content of a file `include_str!` embeds from inside the crate are not read.
- Code under `#[cfg(test)]` is dropped by reading where the attributed thing ends. A `{ .. }` is read as a list of items or statements or as a comma-separated list by the first word of its header, after attributes and qualifiers: `mod`, `impl`, `trait`, `fn`, `if`, `while`, `for`, `loop`, `else` or nothing is a list of items, any other word (`struct`, `match`, `let`, a name) a comma list, and a `{` inside `(` or `[` is a comma list. A cfg predicate that is not a combination of `test`, `all`, `any` and `not` is kept. An unspaced `a<b` comparison between names is read as the start of generic arguments, and a macro that expands to the attribute is not seen; either may be read as ending in the wrong place. A module file (`#[cfg(test)] mod tests;`) is left out of the scan only when every declaration of it is test-only.
- The workflow check reads each command line of a step's script as a tokenizer and not as a shell, and not what a function, a cd or another step does with it: a command that is defined and called later, an alias, `eval`, `source` or a function named `cargo` in another step is not interpreted, and a step that changes the environment other than through `$GITHUB_ENV`, `$GITHUB_PATH` or a cargo config file, or an action that does, is not seen.
- A step that edits the tree or the toolchain after the policy step is not seen: `sed -i` on a `Cargo.toml`, appending to a kernel source file, or writing a `rust-toolchain` file into `rust/`.
- Only `.github/workflows/rust.yml` is read: `.github/workflows/kernel-spark.yml` and every other workflow are not.
- The workflow's `paths` are matched with this repository's model of GitHub's globs (`core.gates.rust_local.triggers`, negations included) and not by GitHub. Whether GitHub's filter matches a dot-directory such as `.cargo/**` has not been verified, which is why the workflow also lists `**/.cargo/**` and `.cargo/config*`. `macos-latest` is taken to be the runner for `aarch64-apple-darwin`.
- Only the cargo config files of the repository root and of `rust/` are read: one above the repository, in `CARGO_HOME` or in a member crate's own `.cargo` directory, and the environment of the machine that runs the gate, are not.

cargo-deny was considered for the source and ban checks and is not adopted: the check above
already reports a non-registry source and a version change by name, and a second tool would be one
more thing CI downloads.

**What the policy cannot say yet.** The egress and sandbox code of `ds-native` (`contain`,
`egress`) is kernel, but Cargo has no per-module dependencies, so it has no closure of its own.
The policy therefore records the whole of `ds-native` as kernel-adjacent with its current closure
as the list, which includes `tree-sitter`, and holds the kernel modules separately: the checker
scans every file of them, new ones included, and fails if they name any crate other than `libc`,
`serde_json`, `thiserror` and `windows-sys`. The same fact reaches `ds-checks`, which uses
`ds_native::contain` and so links the code-analysis crates; its list includes them. Splitting
`contain` and `egress` out of `ds-native` into a crate of their own would take the code-analysis
crates (`tree-sitter`, its five grammars, `ignore`, `sha2` and what they pull in) out of the
kernel's lists. That is the follow-up this paragraph exists to point at; it is not done here.

### Vendoring

`cargo vendor --locked` on this workspace writes 241 crate directories, 384 MB and about 13,900
files. The kernel closure alone, as it was computed for every target cargo knows (131 crate
versions, 126 distinct crates; the closure above is smaller), is 240 MB and 7,717 files; `libsqlite3-sys`,
`tree-sitter-typescript`, three versions of `windows-sys`, `linux-raw-sys` and the
`windows_*` target crates are each 12 to 21 MB. This repository is public and Apache-2.0, and a
tree that size would dwarf the 26k lines of source it supports and make every dependency bump
a review of tens of thousands of lines nobody reads. So the sources are not committed.

What is verified instead, in CI: `Cargo.lock` is committed and every build uses `--locked`;
`cargo fetch --locked` downloads exactly the locked sources, which cargo checks against the
lock's checksums; and the kernel crates then build with `--frozen --offline`, so the build
cannot reach for anything the lock did not name. The residue: the registry (crates.io) must be
reachable at fetch time, and a yanked or removed crate stops the fetch. If that risk is judged
too high, vendoring is reopened for the kernel closure only, ideally after the closure is
smaller (`windows-sys` and the code-analysis crates make up most of it).

### Admitting a dependency

A new third-party crate in a kernel crate, or a new version that changes what it pulls in, goes
through these steps in one pull request:

1. **Reason.** The pull request says what the crate is for and why the standard library, a crate
   already on the list, or a few lines of code will not do. The reason goes in the `direct` entry
   of `canonical/policies/kernel-dependencies.yaml`. A request for TLS or a
   network client is a change to this document first (see above).
2. **Review.** Read what the crate and its new transitive crates do at build time (`build.rs`,
   proc macros) and at run time, who maintains them, and their license. Run
   `python -m core.gates.kernel_dependencies --observed` to see the new closure, and put every
   new transitive crate on the list as `name@version`. The diff of that file is the review
   surface: a reviewer sees each crate that enters the kernel, and each version that changes.
3. **Pin.** Commit the updated `rust/Cargo.lock`. The exact version and checksum are what CI
   builds (`--locked`); a bare `cargo update` that changes the lock is a dependency change and
   is reviewed as one, and the check fails on it until the pin in the policy file is updated.
4. **Vendor or lock.** Until vendoring is adopted (see above) the lock and the offline build are
   the pin. If the kernel closure is ever vendored, the vendored tree is committed in the same
   pull request as the crate.
5. **Approval.** The repository owner (the operator) approves a pull request that changes the
   policy file, a kernel `Cargo.toml` or `rust/Cargo.lock`. A new or removed crate, a new
   version of an admitted one, a new or renamed workspace crate and a direct dependency without a
   reason cannot pass the check without the policy file changing, and a source other than the
   registry (a path or git crate, a source replacement, a patch) cannot pass it at all, so each
   shows up in a diff the owner reads or does not merge; an author does not add a crate and its
   allow-list entry and merge on their own review. What the check cannot see is listed under
   "What the check does not cover" above, and a reviewer reads for it: a feature that is switched
   on, for one.

Removing a dependency also goes through the policy file: the check fails until the entries it
no longer needs are deleted.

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

### Slice 2: the event validation decision core in SPARK: passes, linked and decided below

- All vectors pass: 122 events, 28 UUIDs, 44,933 timestamps, 12 route cases.
- The prover discharged 339 of 339 checks (59 by flow analysis, 280 by provers), with nothing
  unproved or justified (430 of 430 after the C ABI layer was added). A proof takes about 48 seconds. Removing one rule from the validation
  loop makes the proof fail, so the proof is not vacuous.
- The escape-hatch check passes: no `pragma Assume` or equivalent. It had ten rules here and has
  twelve now, each triggered by its own fixture.
- Cold build 9.9 s, incremental 0.5 to 1.4 s. The test driver is 575 KB stripped; the core's
  compiled code is about 41 to 104 KB.
- Effort: it compiled first time, but about eight extra proof runs of three to five minutes
  each were needed. The source carries 19 loop invariants, 7 loop variants and 10 asserts.
- Limits: the proof starts after the step that turns JSON into the core's records, which was
  not written at this point (it is now: see "The K1 decision"). The core is stricter than Python for strings over 128 bytes, objects over 16
  keys, ISO week dates and non-ASCII separators. The contracts prove the code does what the
  rules say, not that the rules are right. The validator has no per-route required-keys rule;
  required keys come from the JSON Schema, and the core models the real rules.

## The K1 decision (2026-12-29): the SPARK core ships as an optional component

The linking experiment (the core behind a C ABI, linked into a Rust crate) passed on Windows only
and left four things open: the Ada secondary stack forced a global lock (3 of 3 unlocked
eight-thread runs crashed), the Windows link needed hand patches, the JSON to records step was
unwritten, and nothing had run on Linux or macOS. Work order K1 closed those and made the call
by a rule fixed beforehand. The evidence is the two CI jobs of pull request #1116
(`.github/workflows/kernel-spark.yml`): `spark (ubuntu-24.04)` and `spark (macos-15)`, an x86_64
and an Apple-silicon runner, each running the same steps.

**Required check: no. The two jobs are advisory.** The required status checks of branch
protection on `main`, as read from the GitHub API on 2026-12-29, were exactly
`pr-smoke (ubuntu-latest)`, `pr-smoke (macos-latest)` and `pr-smoke (windows-latest)`; neither
`spark (ubuntu-24.04)` nor `spark (macos-15)` is among them, so a red `spark` job does not block a
merge. They run on every pull request to `main` and on every push to `main`, with no path
filter: the workflow first ran only for `kernel/spark/**`, `rust/ds-kernel-spark/**` and itself,
and a change anywhere else that broke the build (a runner image, a cargo setting, an action, a
`.gitattributes` rule) was never seen. Requiring the jobs is a branch-protection setting an
administrator makes on GitHub, not a change to this repository; unfiltered, they can be made
required without the "pending forever" a filtered workflow gives a required check. Until that
is done, whoever merges is the check. The list above is dated provenance, stored with the run figures
(`branch_protection_read` in the file named below): a test cannot reach GitHub, so it checks that
the answer given here agrees with the list and date stored there and that the workflow carries no
filter, and it cannot tell that branch protection has since changed.

**Decision: adopt as an optional component.** The rule said adopt only if all four clauses hold,
and otherwise delete `kernel/spark` and `rust/ds-kernel-spark`. All four held; none failed. The
two that could not be known without CI, (a) and (d), held on the first run that reached them.

| Clause | Result |
|---|---|
| (a) The pinned-toolchain build, replay and proof pass in CI on ubuntu x86_64 and macOS ARM64, every obligation discharged, no `pragma Assume` or suppressing `Annotate` | Met. Both jobs: 430 of 430 checks (78 by flow analysis, 352 by provers), 0 unproved, 0 justified, with `--checks-as-errors=on`; the escape checker's 12-rule self-test and its scan of the shipped sources pass; the replay gives 122 of 122 events, 28 of 28 UUIDs, 44,933 of 44,933 timestamps and 12 of 12 routes. |
| (b) The multi-thread test passes without the global lock | Met. The secondary stack is removed from the core and the library re-proved; the compiler rejects it (`pragma Restrictions (No_Secondary_Stack)` in `kernel/spark/restrictions.adc`). Eight threads times 20,000 calls with no lock pass in the suite and five more times on each CI job, and ten of ten times on Windows. With the previous core and no lock the same test crashed on every run (exit code 0x20474343), reproduced again for this decision. Passing is not the evidence, since the same threads pass when something serialises them. Two tests carry it, and neither may skip in CI: the job sets `DS_SPARK_REQUIRE_WITNESS=1` (and GitHub sets `CI=true`), under which a witness that never sees a call inside the core, or a runner with fewer than three cores for the scaling check, is a failure, and the log prints the core count and shows that exactly one test ran. `spark::probe::calls_run_inside_the_core_at_the_same_moment` (a unit test of the wrapper, on any number of cores) sees two calls inside the core at one instant, by reading the `rc` field the core writes first and last into the verdict it is handed, so a lock held in or around `spark::validate`, of any kind, keeps the count at one; it fails for a mutex, a read-write lock, an atomic spin lock and a channel token. `unserialised_threads_hazard` (in `tests/abi.rs`) checks the answers and, only on three or more cores, that eight threads take well under eight times the time of one, which is what catches a lock in the test file itself; on fewer cores it checks the answers only. |
| (c) A real JSON to records conversion exists and the 122 event vectors replay through it | Met. `convert::event_from_json` takes a `serde_json::Value`; `kernel/spark/events.jsonl` holds the 122 events as JSON text; the replay binary and `tests/abi.rs::vectors_replay_through_the_json_conversion` parse them, convert them, run the linked core and compare with the recorded verdict. A second test shows the conversion reproduces the records `vectors.tsv` recorded for 121 of the 122 (the 122nd is the over-size case, which becomes the core's overflow flag). What the 122 events do and do not cover is stated under "What this does not show" below. |
| (d) The link step needs no hand patching on any platform in CI | Met on both. On Linux and macOS `build.rs` links the static library and `libgnat.a` and nothing else, with position-independent objects; no object is edited, no shim is written, and the Rust build and link print no warning. The Windows repairs (an `objcopy` pass on the partially linked object, two C runtime shims, five extra libraries) are still in `build.rs`; Windows is not in the CI matrix, so this clause is not tested there, and the Windows build is unsupported (below): a local link there still prints the linker warnings LNK4078 and LNK4254. |

Measured numbers. Every figure below is computed from the stored step timings and log facts in
`docs/architecture/kernel-spark-ci-run-52632688131.json` by `tests/unit/test_kernel_spark_ci.py`,
which fails if a figure here differs. The Linux and macOS columns are the jobs of one named run:
[run 52632688131](https://github.com/SeayInsights/dream-studio/actions/runs/52632688131), the push to
`main` that merged #1116 (commit `1fae921b`). It is a cold run in the sense used below: its log shows
`Cache not found` for the toolchain downloads and `No cache found` for the Rust build cache on both
runners, so it downloaded the toolchain and compiled every crate and the Ada library from nothing.
"Cold" in this document means that and nothing else. The same jobs on the pull request head
([run 52625239567](https://github.com/SeayInsights/dream-studio/actions/runs/52625239567), commit
`c6dfd0dc`) restored both caches (the whole job took 4 min 36 s on Linux and 7 min 42 s on macOS), so
that run is cache-restored and none of its times are used here. An earlier version of this table
came from a different pull request run (52622272519) and is replaced. The Windows column was
measured by hand on the author's machine, not in CI, and is not a run.

| | Windows x86_64 (by hand) | Linux x86_64 (cold run) | macOS ARM64 (cold run) |
|---|---|---|---|
| Toolchain download: gnat and gprbuild (with gnatprove) | 426 MB (997 MB) | 502 MB (974 MB) | 212 MB (469 MB) |
| Toolchain fetch (downloaded, not cached), size and hash check, unpack | not measured | 17 s | 12 s |
| `build.sh all`: escape check, replay, library, proof, mutation | proof alone about 1 to 2.5 min | 170 s | 348 s |
| Ada library, cold | 1.2 s | not timed separately | not timed separately |
| Rust crate, cold, release with fat LTO: no Ada / with Ada | 6.0 to 7.2 s / 8.5 to 11.1 s | `cargo test --features ada` step (Ada build, link, tests): 13 s | the same step: 53 s |
| Stripped `replay` binary: no Ada / with Ada | 266,752 B / 613,376 B (+346,624) | 425,456 B / 679,184 B (+253,728) | 402,320 B / 474,384 B (+72,064) |
| Whole CI job | | 4 min 3 s | 8 min 9 s |

The binary sizes are for the small replay crate, so the percentages are large; against the 8.59 MB
Rust binary quoted for the C experiment the added code is roughly 1% to 4%. The Windows column
and that 8.59 MB comparison are hand-measured and are not pinned by the stored file; every
other figure in this section is. In that run the replay
step's own timer gave 4.3 microseconds per event and 67 nanoseconds per grammar check on Linux, 5.3
microseconds and 228 nanoseconds on macOS, and 3.6 ms and 11.0 ms for the replay of 45,095 calls;
about 5 ms was measured on Windows, not repeated. Nothing on Windows was timed on a quiet machine.
The CI Rust toolchain is pinned (`RUSTUP_TOOLCHAIN` in the workflow, release 1.101.0, the one
that run used) the way `toolchain.lock` pins gnat, gnatprove and gprbuild, so a later run is
compared against the same compiler.

Whether a pinned gnatprove runs natively on a macOS ARM64 GitHub runner was the first question.
The publisher (github.com/alire-project/GNAT-FSF-builds) lists
`gnatprove-aarch64-darwin-16.1.0-1.tar.gz` in its release `gnatprove-16.1.0-1` and builds it on a
`macos-15` runner (its `spark_macos-15` job). The job on the pull request fetched it, checked its
size and SHA-256 against `toolchain.lock`, and ran it on `macos-15` (`Darwin 24.6.0 arm64`): GNAT,
gprbuild and gnatprove all ran natively and proved the library.

What this does not show, and what adopting it does not mean:

- **It is not in the shipped binary.** `rust/ds-kernel-spark` is its own cargo workspace; the
  default build of `rust/` never needs Ada, and nothing links it. `ds-events` still has the Rust
  validator, and the SPARK core is a second implementation held equal to it by the vectors. If it
  ever replaced the Rust one, every contributor would need the toolchain (470 MB to 1 GB).
- **The Windows build is unsupported.** Nothing in CI builds it. It builds and passes locally
  with the repairs above (two C runtimes in one process, no unwind records for about 60 KB of core
  code) and the link still prints `LNK4078` and `LNK4254`, but a local pass on one machine is not
  support. It is the platform of the operator's machine, so a Windows job, or removing the
  repairs, is the next step if the component is wired in, and until then no claim here covers it.
- **The 122 events are rebuilt, and 110 of them carry a placeholder payload.** 53 were recorded
  from Python, 68 came from one run of Python, and 1 is synthetic; they are kept in a flattened
  form, and the JSON in `events.jsonl` is rebuilt from it and checked to convert back to exactly
  those records. The flattening kept a payload only as "is it an object", so 110 of the 122
  carry the stand-in `{"k":1}` (the base event of the recorded run) and 12 carry some other value
  or none. No recorded payload was lost that matters to the decision: the core reads `payload`
  only to ask whether it is an object (`Kind_Is (E.Top, K_Payload, Object_Value)`, checked by the
  test), and nothing inside a payload, so a real payload of any content is the same input as
  `{"k":1}`. What the corpus does cover is that question both ways: an object in 111 events, and
  no payload (6), `null`, a number (2), a string and an empty array, which are the answers
  "not an object". It has no boolean or non-empty array payload, no real production event, and
  the conversion has been exercised on these events only. `tests/unit/test_kernel_spark_ci.py`
  recomputes the 110 and the 12 from the file and fails if this paragraph disagrees.
- **One assumption remains in the proof.** GNATprove reports `attribute "Valid" is assumed to
  return True` for the incoming double. It is a limit of the tool, not a `pragma Assume`; the
  refusal of NaN and infinity is covered by Rust tests, not proved. The tests hand the ABI the raw
  bits, not the value the safe wrapper would send (the wrapper clamps an infinity before the call):
  `spark::non_finite_doubles` in `rust/ds-kernel-spark/src/lib.rs` calls `dsk_validate` with NaN,
  positive and negative infinity, in a number entry and in an entry of another kind, and requires
  `DSK_RC_BAD_INPUT` each time, with a finite control accepted. Removing the `'Valid` test from
  `dsk_abi.adb` makes both fail.
- **The proof starts at the records.** What the JSON edge does is tested, not proved, and the
  rules are shown equal to Python's by the vectors, not by the contracts.
- **Stack use** is 47 KB per validation and 70 KB per route lookup (the C records are copied into
  the core's records); a thread stack of 256 KiB works.

## The freeze on porting

The earlier version of this document froze porting Python commands to Rust until the linking
experiment reported. It has reported (above), so the condition the freeze waited for is met. With
the direction that all remaining Python is to be removed, the ports are how that happens; which
ports go first, and what becomes of the finished ones that sit unmerged on branches, is the
operator's decision. The glue still takes no new dependencies.

The harness layers in "Harness layers are Rust" are new Rust code, not ports, so they never
waited for the ports, and they include the Rust halves of the event-log work (replay and the
append-only migration) that they depend on. A new third-party crate for any of them still goes
through "Admitting a dependency".

## What this document does not decide

- Whether `ds-authority` moves to C or SPARK.
- Whether the SPARK core ever replaces the Rust validator in the shipped binary, or is wired into
  `ds-events` at all. It is an optional component that builds and is proved in CI, nothing more.
- Which rules evaluator the harness uses (a native Rust one, or a Cedar decision program
  outside the kernel). A decision record in the rules work order decides.
- Whether the lifecycle model is written in Quint or in TLA+ with Apalache. A decision record in
  the verified-core work order decides.
- Which TLS library, if one is ever needed.
- The final shape of the analytics rollup tables.
- Which provider adapters are built first.
