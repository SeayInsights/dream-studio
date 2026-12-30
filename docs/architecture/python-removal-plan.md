# Removing all remaining Python: inventory and plan

Status: the gate verdicts are vetted by the operator (2026-12-30); the rest is proposed. Work order PYRM-0. Date: 2026-12-29.

Direction (operator, 2026-12-29; recorded in `kernel-language-split.md`): all remaining Python is
removed, whatever is decided about the SPARK core. This document is the inventory that direction
needs and the order the work should run in. **No port work order and no deletion work order is filed
from it until the operator has read it.**

Every table below sits inside a generated block. `py -m core.gates.python_inventory --write` rewrites
the blocks and the per-directory shards under `canonical/python-removal/shards/`;
`tests/unit/test_python_inventory.py` regenerates both and fails when they differ, and the
`python-inventory` gate does the same on every push and in the pr-smoke job (the test file takes one to three minutes there, per operating system, and that is accepted). A block is compared with
what the code renders exactly: there is no tolerance. Nothing in the plan is a number that an edit
moves: prose carries no count (the test fails on one, in any phrasing) and the generated tables list
rows, not totals.

The reason is the merge. Git merges the plan by lines, so a table with a "files" column would have two
pull requests that each add a file to one surface both rewrite that line (65 to 66), merge without a
conflict to the wrong total, and leave the base failing the gate until someone ran `--write`. With
rows only, a change to one directory edits that directory's shard and, at most, the plan row that
names it, so two pull requests in different directories merge cleanly and the merged tree is current
without another `--write` (a test merges disjoint branches in a scratch clone and checks the gate). Two pull requests that
add rows next to each other in one shard (files whose names sort next to each other, in one
directory) do conflict, as an ordinary textual conflict; that is accepted, and it is never silent.
Every count (files and lines per class, per surface and per step, the `ds` command counts, the
dispositions per rule) is printed on demand by `py -m core.gates.python_inventory --report`, from the
rows in the shards and the checkout.

## What was inventoried

A tracked file is Python-bearing when it is

- a `.py`, `.pyi` or `.pyw` file, or a script whose first line is a Python shebang;
- a Jupyter notebook (`.ipynb`) with a Python kernel and at least one code cell that holds a line
  that is not a comment or a magic: the code cells are the program, the output cells are data;
- a workflow, policy manifest, shell (`.sh`, `.bash`, `.zsh`, or a file with a shell shebang),
  PowerShell or batch script, Makefile, Dockerfile, editor or MCP configuration or template that runs
  a Python interpreter;
- a Python packaging or lint configuration;
- Rust code that reads `DS_PYTHON`, starts an interpreter, or calls a helper that does (below).

Prose is not inventoried. `canonical/rules.yml` is not either: it names Python files and tests but
runs nothing. Neither are the files of `templates/security/mitigations/`: their
`verification_test` strings are remediation advice that a report shows to a person, run by no Dream
Studio code, so they are not embedded Python whatever command they quote (the whole directory is
treated alike, not the files that happen to quote `python -c`).

The classification rules are stated in the docstring of `core/gates/python_inventory.py` and are the
whole definition; a Python file no rule places fails the check.

What the inventory cannot see: the pack catalog (`dream_catalog`) is installed from outside this
repository and its Python is not in this tree; the shipped code imports it (it is in the undeclared
imports table below). The hook commands a user's `~/.claude/settings.json` holds are written by the
installer and are not tracked here either; `emitters/claude_code/run.py` says in its own comments
that a hook runs it as a module. Both are in scope of the direction and are listed under "What
cannot be ported".

Classes: **shipped** reaches a user (the wheel's modules reachable from the `ds` console script or
a daemon or server entry, the launchers, the dependency manifests, shipped data, and Rust code that
starts a Python interpreter); **tooling** is build, CI or contributor machinery (gates, workflows,
scripts, golden recorders, lint and type-check configuration); **test** is the Python suite and the
files that drive it. The class, kind and rule of every file are in the shards.

### Shipped but reached by nothing

A packaged module is reached when a user entry or a CI, gate or script command can run it. The
analysis follows static imports (including imports inside functions and `importlib.import_module`
with a literal) and the ways a module is started or loaded without being imported:

- a path built from constants and resolved against the file's own directory or one above it:
  `Path(__file__).with_name("x.py")`, `root / "interfaces" / "cli" / "x.py"`, `os.path.join(...)`;
- a command written in a string, `python interfaces/cli/ds.py`, which is also how the advice the
  program prints names it;
- an argument list that starts an interpreter, `[sys.executable, "x.py", ...]`, and a module run with
  `-m` or `runpy.run_module`;
- a bare name that resolves only because the script's directory is on `sys.path`:
  `importlib.import_module("x")` or `import x` after a `sys.path` insert.

Docstrings are not read: a module that merely mentions another is not a launch. A packaged module
that none of these reaches is classified shipped with a `reach` of `tests-only` or `none`. These are
the candidates for deletion, not ports: the repository's rule is that code reachable only from tests
is dead and is removed with its tests. The table is the list step 1 works from, and step 1 deletes
only what is on it.

<!-- pi:begin unreached (generated by py -m core.gates.python_inventory --write; do not edit by hand) -->

| Packaged module | Reached from |
|---|---|
| `core/decisions/__init__.py` | tests-only |
| `core/decisions/discovery.py` | none |
| `core/decisions/emitter.py` | tests-only |
| `core/decisions/query_api.py` | none |
| `core/decisions/query_engine.py` | tests-only |
| `core/decisions/schema.py` | tests-only |
| `core/findings/render.py` | tests-only |
| `core/gates/secret_scan.py` | tests-only |
| `core/gates/sql_comments.py` | none |
| `core/learning/__init__.py` | none |
| `core/learning/gotcha_scanner.py` | none |
| `core/learning/lesson_threshold.py` | tests-only |
| `core/projections/workflow_consumer.py` | none |
| `core/projections/workflow_metrics.py` | none |
| `core/release/repo_publication_readiness.py` | tests-only |
| `core/research/__init__.py` | none |
| `core/research/store.py` | tests-only |
| `core/storage/__init__.py` | none |
| `core/storage/document_store.py` | tests-only |
| `core/storage/document_store_crud.py` | none |
| `core/storage/document_store_schema.py` | none |
| `core/utils/prompt_assembler.py` | tests-only |
| `core/verified_runs/receipts.py` | tests-only |
| `interfaces/cli/check_migrations.py` | tests-only |
| `interfaces/cli/ds_work_order.py` | tests-only |
| `interfaces/cli/ds_work_order_core.py` | none |
| `interfaces/cli/ds_work_order_parser.py` | none |
| `interfaces/cli/init_security_state.py` | none |
| `interfaces/cli/migrate_to_db.py` | tests-only |
| `interfaces/cli/repo_publication_readiness.py` | none |
| `interfaces/cli/research_cache.py` | none |
| `interfaces/cli/resume_from_handoff.py` | none |
| `interfaces/cli/session_analytics.py` | none |
| `interfaces/cli/session_parser.py` | none |
| `interfaces/cli/source_ranker.py` | tests-only |
| `interfaces/cli/spec_risk_check.py` | none |
| `shared/__init__.py` | tests-only |
| `spool/session_harvester.py` | tests-only |

<!-- pi:end unreached -->

A module that the analysis reaches only through a launch is live, and is **not** on that list. The
launches it found:

<!-- pi:begin launched (generated by py -m core.gates.python_inventory --write; do not edit by hand) -->

| Packaged module | Started or loaded by |
|---|---|
| `core/gates/pre_push.py` | `core/projects/standards.py` |
| `core/verified_runs/probe_runner.py` | `core/verified_runs/probe.py` |
| `interfaces/cli/backfill_token_sessions.py` | `interfaces/cli/setup_steps.py` |
| `interfaces/cli/runtime_recovery.py` | `interfaces/cli/runtime_preflight.py`, `scripts/docker_runtime_check.py` |
| `interfaces/cli/studio_backup.py` | `core/config/state.py` |

<!-- pi:end launched -->

`reach: tooling-command` marks packaged modules that only a CI, gate or script command names (for
example `core.release.changelog`, run by the release workflow, and the `interfaces/cli/setup*`
scripts run by the Makefile). They are tooling that happens to sit inside the wheel's packages.

`core/gates/pre_push.py` is on that list by advice only: the one thing that starts it from shipped code
is an error string in `core/projects/standards.py` that tells a user project to run
`python -m core.gates.pre_push`. That makes it shipped for the purpose of this inventory, and no more:
nothing in the installed product imports it. Step 2 replaces it (a Rust runner reads the same
manifest), and deleting the advice is part of that step.

The analysis is static and heuristic. A launch that is computed at run time, or that lives in a file
outside the tree (a user's hook command, a catalog pack), is invisible to it, so a deletion work order
greps for the module's name across the repository, the installer and the skills before it deletes
anything. Three places read text rather than syntax and say so: the Rust scan (a helper is found by
its name and by the files that can see it; an interpreter is a literal that is the first argument of a
function that builds or runs a command, an argv-shaped array, or a whole command line, so
`vec!["python3", script]` and a name built at run time are missed, and a command line quoted as test
data is counted), the shell and batch scripts (an interpreter at the start of a command, in an exec
form or in a variable counts; a word in an `echo` does not), and the launch forms above (a path
built by anything other than constants and `with_name`, `join`, `/` and `__file__.replace` is not
seen).

## Shipped surfaces and what replaces them

A surface is a set of files that is replaced as one thing (the first matching glob of `SURFACES` in
the generator places a file). `Rust replacement` is generated: the crates whose "Python reference"
column in `rust/README.md` names a file of the surface, plus one declared crate for the `ds` router and
commands (`ds-cli`, the `ds-rs ds` compat layer). `none yet` means no crate names any file of the
surface. `Named by a crate` says whether every shipped Python file of the surface, some of them or
none is named by a crate's row. `Not covered` is generated too, and is what a named crate leaves
out: a crate that is in part a sidecar and not a port (a reference cell of its README row says none), a daemon loop
that no crate names, a crate the README says carries its surface in part. Tests are attributed to
the surface of the module they are about.

<!-- pi:begin surfaces (generated by py -m core.gates.python_inventory --write; do not edit by hand) -->

| Surface | Rust replacement | Named by a crate | Not covered |
|---|---|---|---|
| `ds-router` | ds-cli, ds-queries | some | ds-cli carries it in part (rust/README.md) |
| `ds-commands` | ds-cli, ds-cmds, ds-doors, ds-queries | some | ds-cli carries it in part (rust/README.md) |
| `installer` | ds-cmds, ds-install | some | - |
| `mcp-server` | none yet | none | - |
| `run-api` | none yet | none | - |
| `spool-daemon` | ds-doors, ds-events, ds-spool | some | no Rust daemon loop: the loop that calls it, `core/projections/runner.py`, is named by no crate |
| `hook-emitters` | none yet | none | - |
| `gates` | ds-authority, ds-doors | some | - |
| `event-store` | ds-doors, ds-events | some | - |
| `authority` | ds-authority, ds-checks, ds-cmds, ds-doors, ds-queries | some | - |
| `verified-runs` | ds-native | some | ds-native is a sidecar, not a port (it ports only pyfunctions; the rest of it has no Python reference in its README row); the harness starts it as `ds-rs` from context_packet, diagnostics, duplicates, egress, native, proc, pyfunctions, session |
| `projections` | ds-authority, ds-projections | some | `core/projections/runner.py` is a daemon loop that no crate names |
| `analytics` | ds-analytics | some | no Rust daemon loop: the loop that calls it, `core/projections/runner.py`, is named by no crate |
| `release-and-readiness` | none yet | none | - |
| `packaging` | none yet | n/a | - |
| `ci-and-build` | n/a: tooling | n/a | - |
| `user-project-python` | n/a: Rust code, the Python it starts is not Dream Studio's | n/a | - |
| `golden-recorders` | n/a: tooling | n/a | - |
| `skill-templates` | none yet | none | - |
| `other-shipped-modules` | ds-checks, ds-store | some | no Rust daemon loop: the loop that calls it, `core/projections/runner.py`, is named by no crate |

<!-- pi:end surfaces -->

The `ds` command tree is the measure of the cutover; how many leaf commands are routed to Rust and how
many run only in Python is printed by `py -m core.gates.cutover_counts --print` (and in `--report`).

Surfaces that name a Rust replacement still ship Python: the crate is a port with a parity test,
not the end of the Python. The surface is gone when its command routes are all in Rust and the
launcher's fallback to Python is removed.

The surfaces `verified-runs` and `spool-daemon` need the marker. `ds-native` (contained execution,
the egress proxy, the AST and repo-map index, context packets) is real Rust that the Python harness
already calls as the `ds-rs` binary. Its README row has three reference cells: the AST index ports one
Python module (`pyfunctions`, with `ast_parity.rs` as its oracle), and the containment and egress
parts name none, so the harness is not replaced by it: the orchestration, the providers and the
receipts stay Python until a port names them. `ds-spool` ports the claim and ingest state machine, but the loop that calls it, the
projection runner daemon, is Python and named by no crate, so there is no Rust daemon.

The installer has a replacement that is designed but not built: it builds a Python application (a
wheel, a virtual environment and pip) and its replacement is the Python-free install in
`rust/CUTOVER.md`, "Appendix: installing and updating without Python". The MCP server and the run
API have no design yet: they are FastAPI applications, and their replacement needs an HTTP server in
Rust. The operator decided on 2026-12-30 that the transport is hand-written and adds no dependency (a
loopback listener over the standard library), so nothing here goes through "Admitting a dependency".

### Python the shipped application imports from outside the standard library

<!-- pi:begin third-party (generated by py -m core.gates.python_inventory --write; do not edit by hand) -->

| Declared dependency | Imported by shipped code in |
|---|---|
| pydantic | `core/events` |
| jsonschema | `core/validation`, `core/work_orders`, `integrations` |
| pandas | nothing |
| numpy | nothing |
| scipy | nothing |
| statsmodels | nothing |
| scikit-learn | nothing |
| Jinja2 | nothing |
| PyYAML | `core/expansion`, `core/gates`, `core/learning`, `core/prd`, `core/projects`, `core/work_orders`, `interfaces/cli`, `templates/security` |
| psutil | nothing |
| networkx | nothing |
| cachetools | nothing |
| fastapi | `integrations` |
| uvicorn | `interfaces/cli` |
| httpx | nothing |
| python-multipart | nothing |
| regex | nothing |
| pathspec | nothing |

<!-- pi:end third-party -->

A declared dependency that no shipped file imports is declared and unused; removing it from
`pyproject.toml` and the requirements files is free and does not wait for any port. The ones that
are used decide what Rust needs: YAML parsing for the policy manifests and pack manifests, JSON
Schema validation (Draft 2020-12) for the MCP tool arguments, and the two HTTP servers. No shipped
module imports the numerical libraries.

The shipped code also imports names that `pyproject.toml` does not declare. Each is a real
dependency of the port, because deleting Python does not delete what the Python was calling:

<!-- pi:begin undeclared (generated by py -m core.gates.python_inventory --write; do not edit by hand) -->

| Imported name | Imported by shipped code in |
|---|---|
| `dream_catalog` | `core/config` |
| `duckdb` | `core/analytics` |
| `elftools` (pyelftools) | `templates/security` |
| `pefile` | `templates/security` |
| `starlette` | `integrations` |
| `tomli` | `(root)` |

<!-- pi:end undeclared -->

`pefile` and `pyelftools` (imported as `elftools`) read Windows and Linux binary headers for the
security ETL script `templates/security/etl/header_analysis.py`, which imports each inside the function
that needs it and reports "not installed" when it is absent. `duckdb` is the analytics store:
`core/analytics/duckdb_store.py` imports it at the top and refuses to load without it, so the
missing declaration is a packaging defect that stands whether or not Python is removed (the Rust
side has `ds-analytics` over the same store). `dream_catalog` is the pack catalog, installed from
outside this repository. The Rust port has to decide for the binary readers whether it keeps the
capability (a crate, or a subprocess) or drops it. `dream_catalog` is not ours to port: its
replacement is a decision for whoever owns the catalog. The remaining rows are not new
dependencies: `starlette` is installed with `fastapi`, which declares it transitively, and `tomli`
is the fallback `compat.py` imports when `tomllib` is missing, which the declared minimum Python
version already provides, so that import is dead and goes with the shim.

### Rust code that runs Python

A Rust file runs Python when it names an interpreter itself (`DS_PYTHON`, `Command::new("py")`) or
when it calls a helper that does. The helpers are found in the Rust sources, never listed by hand:
`common::usable_python` in the test crates, and `ds_golden::golden`, `ds_golden::when_checking`
and `ds_golden::Python`, which run the Python reference in `DS_GOLDEN=check` and `record` modes.
A public function or type of a test-support file, or of a crate only tests use, whose body names an
interpreter or calls another such helper is one; the last column names what each file uses.

<!-- pi:begin rust-python (generated by py -m core.gates.python_inventory --write; do not edit by hand) -->

| Rust file | Class | Runs Python through |
|---|---|---|
| `rust/ds-analytics/tests/aggregate.rs` | test | `Python`, `golden` |
| `rust/ds-analytics/tests/parity.rs` | test | `golden`, `when_checking` |
| `rust/ds-authority/tests/artifacts_parity.rs` | test | `usable_python` |
| `rust/ds-authority/tests/business_parity.rs` | test | `run` |
| `rust/ds-authority/tests/close_advisories_parity.rs` | test | `golden` |
| `rust/ds-authority/tests/close_exec_parity.rs` | test | `golden` |
| `rust/ds-authority/tests/close_gates_parity.rs` | test | `usable_python` |
| `rust/ds-authority/tests/close_review_parity.rs` | test | `golden` |
| `rust/ds-authority/tests/common/mod.rs` | test | `DS_PYTHON`, `golden` |
| `rust/ds-authority/tests/parity.rs` | test | `golden` |
| `rust/ds-authority/tests/projections_parity.rs` | test | `run` |
| `rust/ds-authority/tests/pytext_parity.rs` | test | `usable_python` |
| `rust/ds-checks/src/executor.rs` | shipped | `DS_PYTHON` |
| `rust/ds-checks/tests/common/mod.rs` | test | `DS_PYTHON` |
| `rust/ds-checks/tests/executor_parity.rs` | test | `usable_python` |
| `rust/ds-checks/tests/gates_parity.rs` | test | `usable_python` |
| `rust/ds-checks/tests/main_ci_parity.rs` | test | `golden` |
| `rust/ds-checks/tests/shlex_parity.rs` | test | `usable_python` |
| `rust/ds-cli/src/compat/pulse.rs` | test | `golden` |
| `rust/ds-cli/src/main.rs` | shipped | `DS_PYTHON` |
| `rust/ds-cli/tests/local_reads_parity.rs` | test | `Python`, `golden` |
| `rust/ds-cmds/tests/cli_parity.rs` | test | `check` |
| `rust/ds-cmds/tests/common/mod.rs` | test | `golden` |
| `rust/ds-doors/tests/authority_parity.rs` | test | `check` |
| `rust/ds-doors/tests/close_parity.rs` | test | `DS_PYTHON`, `check` |
| `rust/ds-doors/tests/common/mod.rs` | test | `Python`, `golden` |
| `rust/ds-doors/tests/doors_parity.rs` | test | `check` |
| `rust/ds-doors/tests/operator_parity.rs` | test | `check`, `golden` |
| `rust/ds-doors/tests/probe_parity.rs` | test | `check_reads` |
| `rust/ds-doors/tests/quote_parity.rs` | test | `Python`, `golden`, `when_checking` |
| `rust/ds-doors/tests/reference_harness.rs` | test | `DS_PYTHON`, `golden`, `run_reference` |
| `rust/ds-doors/tests/status_parity.rs` | test | `check` |
| `rust/ds-doors/tests/symptom_parity.rs` | test | `check_reads` |
| `rust/ds-doors/tests/telemetry_parity.rs` | test | `golden`, `run_reference` |
| `rust/ds-events/tests/parity.rs` | test | `Python`, `golden`, `when_checking` |
| `rust/ds-events/tests/validator_parity.rs` | test | `golden` |
| `rust/ds-golden/src/hermetic.rs` | tooling | `DS_PYTHON` |
| `rust/ds-golden/src/lib.rs` | tooling | `DS_PYTHON` |
| `rust/ds-golden/tests/hermetic.rs` | test | `DS_PYTHON` |
| `rust/ds-install/tests/app_parity.rs` | test | `golden` |
| `rust/ds-install/tests/doctor_parity.rs` | test | `golden`, `interpreter` |
| `rust/ds-install/tests/parity.rs` | test | `golden` |
| `rust/ds-install/tests/runtime_parity.rs` | test | `golden` |
| `rust/ds-native/tests/ast_parity.rs` | test | `DS_PYTHON` |
| `rust/ds-projections/tests/parity.rs` | test | `golden` |
| `rust/ds-queries/tests/parity.rs` | test | `golden` |
| `rust/ds-queries/tests/parity_projects.rs` | test | `golden` |
| `rust/ds-spool/tests/parity.rs` | test | `Python`, `golden`, `when_checking` |
| `rust/ds-store/tests/parity.rs` | test | `golden` |
| `rust/ds-store/tests/rollback.rs` | test | `golden` |

<!-- pi:end rust-python -->

The files of class test run the live Python reference beside the port; step 0 converts every one of
them to golden fixtures, so this table is that step's work list. `ds-golden` is the recorder
machinery and goes with the recorders. The shipped Rust files are different in kind. `ds-checks`'
executor runs `<python> -m pytest` for a bare TEST-CHECK target, and `ds-cli` takes a `DS_PYTHON`
option for the same reason. That is Python the **user's project** uses to run its own tests, not
Python Dream Studio ships; deleting Dream Studio's Python does not delete it. They are the surface
`user-project-python`. It is a decision for the operator: keep it as an explicit, configurable
command (the default stops being `python3`), or require every TEST-CHECK to name its command.

### Files that name a Python file that does not exist

<!-- pi:begin dangling (generated by py -m core.gates.python_inventory --write; do not edit by hand) -->

| File that names a Python file that is not tracked |
|---|
| `scripts/dev.ps1` |

<!-- pi:end dangling -->

These are broken references today, independent of the removal. The names are the
`unresolved_targets` of each row in the shards (they are not repeated here: a document may not name
a path that is not in the tree). They are listed so that the deletion of Python does not inherit
them; each is deleted or repaired by the work order that touches its file.

## The gates

<!-- pi:begin gates (generated by py -m core.gates.python_inventory --write; do not edit by hand) -->

Gates of `canonical/policies/pre-push.yaml` that are not started as a Python command: none.

<!-- pi:end gates -->

The pre-push runner (`core/gates/pre_push.py`, with `core/gates/registry.py`) is itself Python (it is
shipped only by the advice described under the launched table, and Step 2 replaces it), and
so is the wrapper that starts the Rust gate (`core/gates/rust_local.py`). Until a Rust runner reads
`canonical/policies/pre-push.yaml`, every push goes through Python, so the runner is the first gate
work and no Python gate can be deleted before it. The verdicts below are proposals for the operator:
`delete` means the thing the gate polices (Python source, Python packaging, the Python test suite)
is gone with the Python, `port` means the rule survives and is rewritten as a Rust check by a work
order that carries its own tests.

<!-- gate-verdicts:begin -->

| Gate | Verdict | Why |
|---|---|---|
| `format-check` | delete | black formats Python; `cargo fmt --check` is already part of `rust-local` |
| `lint-check` | delete | the flake8 baseline polices Python; clippy with warnings denied is already part of `rust-local` |
| `test-suite` | port | the evals are behaviour checks; they run as Rust tests or as recorded evals when the suite is converted |
| `pin-tests` | port | exact-set pins of schemas and contracts survive as Rust tests over the same data files |
| `fires-tests` | port | the map of every guard to a test that plants its violation survives; each fires-test is rewritten as a Rust test beside the Rust guard it proves, and the checker reads the same map |
| `rule-enforcement` | port | `canonical/rules.yml` survives; its resolver must learn Rust test ids, and every `enforced_by` that names a pytest node is repointed first |
| `instruction-commands` | port | an instruction may only name a command that exists; the check reads the clap tree instead of the argparse tree |
| `python-inventory` | delete | the ratchet on new Python and the freshness of this inventory; it goes with the last Python file, and until then it is what keeps the plan true |
| `unit-collect` | delete | it collects the Python unit suite |
| `locale-decode` | delete | it polices Python text decoding of files |
| `migration-risk` | port | the SQL migrations and their risk classification outlive Python |
| `rule1-adapters-no-authority` | port | a layering rule; re-expressed as a crate dependency rule beside `kernel-dependencies.yaml` |
| `rule2-projections-readonly` | port | a layering rule, as above |
| `rule3-cli-business-state-writer` | port | a layering rule, as above |
| `security-scan` | port | the anti-patterns are re-specified for Rust code and shell; the Python-AST patterns go |
| `test-isolation` | delete | it polices Python test patching; `ds_golden::hermetic` is the Rust counterpart |
| `fixture-schema-parity` | delete | it polices Python test fixtures against the schema; Rust tests build their databases from the migrations |
| `rule4-ingestor-sole-event-writer` | port | a layering rule; it names `spool/ingestor.py` by path and moves to the Rust ingestor |
| `rust-local` | port | already a Rust gate; only its Python wrapper goes |

<!-- gate-verdicts:end -->

## Python tests

Each Python test file gets one disposition, decided **per test file** by the first rule below that
matches it, not by a mention in a README. A test is frozen only when it imports a shipped module
that an oracle already executes (a golden recorder or a Rust parity test imports that module), which
is evidence the module's behaviour is recorded from live Python. A crate's README row naming a module
is not that evidence, and does not freeze the tests of the module.

<!-- pi:begin disposition-rules (generated by py -m core.gates.python_inventory --write; do not edit by hand) -->

| Rule | Disposition | Decided by |
|---|---|---|
| `D1` | retire | a support file of the Python suite: a conftest, helper, factory or fixture module |
| `D2` | retire | its subject is tooling: a gate, a CI script or a golden recorder |
| `D3` | freeze | its subject is a shipped module that an oracle executes: a golden recorder or a Rust parity test imports it, so the module's behaviour is already recorded from live Python |
| `D4` | retire | it has no subject and reads the repository's documents, manifests or data files, or runs pytest itself: it guards a file or the Python test machinery, not a Python behaviour, and the gate set carries the file's check |
| `D5` | port | its subject is a shipped module that nothing executes as an oracle: the behaviour has to exist after the removal, whatever a crate's README says about the module |
| `D6` | port | no subject (or a module it only uses for setup) and no repository file read: presumed to guard behaviour that survives until a reviewer shows otherwise |

<!-- pi:end disposition-rules -->

**What freeze costs.** A frozen test is deleted with the Python it runs, and what survives is the
fixtures a Rust test replays. So deleting the test loses every behaviour of the module that the
fixtures do not capture: anything the port does not implement, and every assertion the Python test
made that the recorder never asked. Freezing is therefore only safe after step 0 has recorded the
test's own scenarios as fixtures (not the recorder's), and a frozen test whose module has behaviour
no crate ports is re-dispositioned to port before it is deleted. Retiring a document guard costs
the same in a different place: the file stays, and the guard on it survives only as a check in the
gate set that step 2 builds. Their count and the other totals the plan does not carry are printed by
`py -m core.gates.python_inventory --report`.

The rule `D6` (no subject found and no repository file read) is a presumption, not a finding: those
tests are rare, and a reviewer may retire some.

## Order of the work

**Step 0: freeze the oracle.** The Rust parity tests are compared against answers recorded from live
Python (`rust/tools/regen-golden.sh`), and CI runs `DS_GOLDEN=check` to prove the fixtures still equal
the live reference. While any check mode, any `DS_PYTHON` test or any recorder exists, Python
cannot be deleted, and while Python can still change, a fixture can silently go stale. So, first:

1. Record every fixture, review the diff once, and make the committed fixtures the source of truth.
2. Convert each live-Python parity test (the files of class test in the Rust table above) to a golden
   fixture, so a plain `cargo test` needs no interpreter anywhere. The Python
   `tests/install_checks/test_ds_rust_routing*.py` files are not part of this item: they drive the
   router with the installed binary, are filed `port` (rule `D5`), and are rewritten as Rust tests at
   step 3.
3. Record the scenarios of the Python tests marked `freeze` as fixtures a Rust test reads, before
   any of them is deleted (see the cost of freeze above).
4. Only then stop treating Python as a reference: keep `DS_GOLDEN=check` in CI until the last
   recorder is deleted (step 7), never after.

Nothing later in this list is safe before step 0, because every later step deletes a recorder's input.

**Step 1: delete what nothing runs.** Only the modules in the "Shipped but reached by nothing"
table, with their tests, the declared dependencies nothing imports, and the broken references above.
A module that is not on that table is not deleted by this step, however unused it looks, and a module
on it is re-checked against the launch forms before it goes. This shrinks the surface every later
step has to look at and needs no Rust.

**Step 2: the gate runner.** A Rust pre-push runner reading `canonical/policies/pre-push.yaml`, the
`rules.yml` resolver for Rust tests, and the gates marked `port`. Retire the gates marked `delete`
with the Python suite, not before. After this step a push no longer needs Python.

**Step 3: the router grammar.** `rust/CUTOVER.md` records that most unrouted commands take a flag or
a positional, and the router carries only `--home`. A per-route grammar (checked against argparse's
accepted set) is the change that lets the remaining leaf commands be routed at all. Without it a
port is built and nothing calls it.

**Step 4: the surfaces, leaves first.** Order by what depends on what: the event store and the spool
(mostly there), the authority and the work-order doors (large, partly there), the `ds` commands that
read and write them, projections and analytics, then the surfaces with no crate yet: the installer
(its design exists), the verified-run harness (needs process, Docker and WSL control that
`ds-native` has only in part), the hook emitter, the MCP server and the run API (an HTTP decision),
the security ETL scripts. Each surface is a work order with the parity tests of its tests marked
`port` or `freeze`.

**Step 5: the installer and the launchers.** `ds self-install` stops building a Python application.
The launchers (`ds.cmd`, `ds.ps1`, `install.ps1`, `install.sh`) lose their Python fallback and their
interpreter probe. Existing installs keep a Python app directory until they run the new installer,
so the fallback stays until the last supported install is a Rust one; this step is the one that
cannot be forced from this repository.

**Step 6: delete the Python.** The wheel's packages, `ds_route.py` and the console script,
`pyproject.toml` and the requirement files, `setup.py`, the Python tests, the lint and type-check
configuration, the Python steps of the workflows, the Dockerfiles that install Python, and the
Python scripts.

**Step 7: delete the oracle.** The recorders under `rust/*/tools`, `regen-golden.sh`, the
`DS_GOLDEN=check` step, `DS_PYTHON`, and the Python half of `ds-golden`. The fixtures stay: they are
now the specification, and a change to one is a reviewed change to behaviour.

The effort of each step is the number of files it touches, and a count moves with every edit, so the
table names what each step touches and `py -m core.gates.python_inventory --report` prints the count
(`[effort]`), with the size of every surface:

<!-- pi:begin effort (generated by py -m core.gates.python_inventory --write; do not edit by hand) -->

| Step | What it touches |
|---|---|
| Step 0 | Rust test files that run live Python, to freeze as fixtures |
| Step 0 | golden recorders |
| Step 1 | shipped modules that nothing runs |
| Step 1 | files that name a Python file that does not exist |
| Step 2 | gates of the pre-push manifest |
| Step 3 | `ds` leaf commands that run only in Python |
| Step 4 | shipped surfaces that carry Python (each is a work order) |
| Step 5 | launchers and dependency manifests |
| Step 7 | golden recorders |

<!-- pi:end effort -->

## What cannot be ported, and why

These are not ported byte for byte, or not by this repository alone. Each needs a decision, not a
port.

- **Commands whose answer is the Python source tree.** `ds version`, `ds validate`, `ds doctor`,
  `ds migrate status` read the migrations and the checks of the Python tree beside the code
  (`code_root()`, `is_source_checkout()`); `rust/CUTOVER.md` ("Stay on Python, and why") records
  that Rust cannot see them. When no Python tree exists they are re-specified over what the binary
  carries (migrations embedded at build time), not ported.
- **Commands with a clock or a random source in their output.** `analyze aggregate`, `mcp token`
  generation and rotation, backup identifiers. No fixture can be compared byte for byte; the parity
  test compares shape and the invariants.
- **Commands that need a model, a container or a clone.** `prove`, `eval --live`, `grader probe`,
  `verified-run start` and `queue run`. They are nondeterministic by nature: there is no golden. They
  are ported with contract tests that run against a stub provider, and the live path is exercised
  only by a check that is run on purpose.
- **Python the user's project runs.** The TEST-CHECK executor runs `<python> -m pytest` in a
  work order's own project; a project with Python tests still needs a Python. Removing Dream
  Studio's Python does not remove that dependency, and the work order acceptance criteria that name
  a pytest node keep naming one.
- **Installed state outside the repository.** Existing virtual environments under `<home>/app`,
  launchers on a user's `PATH`, and hook commands in `~/.claude/settings.json` that invoke Python.
  The new installer replaces them, `retire_studio_hooks` (already ported in `ds-install`) removes the
  old hook entries, and a user who never updates keeps working with the Python fallback.
- **The pack catalog.** `dream_catalog` is installed from outside this repository; its Python
  and its replacement are not decided here.
- **The Python test suite as Python.** Tests of Python tooling, of packaging and of the suite's own
  isolation have nothing to port; they retire with it. Their intent is carried, where it survives,
  by the Rust equivalents named in the gate table.
- **Third-party numerical Python.** No shipped module imports it (see the dependency table), so
  nothing is lost; the declared dependencies are removed at step 1.

## What depends on the SPARK decision

K1 is decided: the SPARK core is adopted as an optional component (`kernel-language-split.md`, "The
K1 decision"). Nothing in the shipped binary links it. So no step above depends on it, and the order
holds under either outcome. What it changes is one small item: the SPARK build's CI step runs
`kernel/spark/check_no_escapes.py` (Python, with its self-test and its test files) and the
event vectors in `kernel/spark` were recorded from Python. Because the component is adopted, that
checker is **ported to Rust** at step 4 and its vectors are frozen at step 0; had K1 dropped the
component, the checker and its tests would have been deleted with it instead. Wiring the SPARK core
into `ds-events` is a separate decision this plan does not take.

## Decided by the operator, and what is still open

Decided on 2026-12-30:

- The gate verdicts above are right.
- The HTTP transport of the MCP server and the run API is hand-written. No HTTP crate, no new
  dependency that could carry a vulnerability.
- The optional binary readers (`pefile`, `pyelftools`, used only by the binary scan step in
  `templates/security/etl/header_analysis.py`) are replaced by a hand-written header check in Rust for
  the few properties the step reports (signature block present, debug symbols stripped, trusted
  interpreter, symbols stripped, no writable executable section). It is scheduled last at step 4 with
  the other security scripts, and no library is added.
- The launchers' Python fallback is removed when everything has moved off Python and the tests pass
  (step 6). It is not kept for installs that have not updated.

Open, with the recommendation of this plan:

- The user-project Python executor. Recommended: the default stops being Dream Studio's own
  interpreter; a project declares its test command (`test.command` in `.dream-studio/standards.yml`,
  already supported) and a project with Python tests declares `python -m pytest` itself.
- Where release binaries come from once the installer no longer builds an application. Recommended:
  none are published while the operator is the only installer; the installer builds from source with
  a locked build, which also keeps a downloaded binary out of the trust path. A release pipeline is a
  decision for the day a second machine needs one.
- What becomes of `dream_catalog`.
