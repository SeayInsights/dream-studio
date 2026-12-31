# Rust port

The Rust port of the Dream Studio authority layer, built from the database up. Python
stays the reference: every Rust component is tested for parity against the Python
implementation it replaces, and a component is only counted as ported once that parity
test exists and can fail. For `ds-events`, `ds-spool`, `ds-store`, `ds-projections` and `ds-analytics` the
reference answers are frozen golden fixtures (see "Golden fixtures"), as are most of `ds-authority`'s,
`ds-doors`' and `ds-checks`' (main CI); the rest of those still run live Python.

## Crates

| Crate | Ports | Python reference | Parity test |
|---|---|---|---|
| `ds-store` | migration runner, schema inspection, the rollback runner (`rollback.rs`: reverts the newest migrations with the paired `core/event_store/migrations/rollback/*.sql` files) | `core/config/sqlite_bootstrap.py`; the rollback runner has no Python counterpart, the reference is Python's `split_statements` executing the reverse files | `ds-store/tests/parity.rs` builds one database with the port from the shipped migrations and compares schema version and every `sqlite_master` row with what Python's runner left (golden fixtures `schema_latest`, `schema_capped_150`). `ds-store/tests/rollback.rs` seeds a head database, reverts one copy per target with Python executing the reverse files (recorded in `rollback_reverts.json`) and one with the port, and compares `sqlite_master` and every row of every table at seven targets; it also applies each reverse file from the head down and compares the schema with a fresh database migrated to the version below, and covers every refusal and the all-or-nothing behaviour; 16 mutants of the runner were killed |
| `ds-events` | dual-canonical event writer, correlation ids, routing registry, `canonical_events` reader, the validation gate in front of the writer (`EventStore.write_event`) | `spool/ingestor.py` (`_write_to_dual_canonical`), `core/correlation/composer.py`, `config/event_type_registry*.py`, `core/event_store/event_store.py` (`query_events`, `write_event`) | `ds-events/tests/parity.rs` writes the same envelopes with the port and compares every row by column and storage class with what Python wrote (a golden fixture), then reads back through both; `routes.json` is regenerated from Python and compared in `DS_GOLDEN=check`; `ds-events/tests/validator_parity.rs` runs events through the port and compares verdict and error list with Python's validator's, and compares about 44,900 timestamp spellings and 28 UUID spellings with the verdicts of the exact Python expressions |
| `ds-spool` | spool writer (atomic write, defaults, required payload keys), the claim/ingest state machine with its failure filing, stale-session cleanup | `spool/writer.py`, `spool/ingestor.py` (`ingest`, `_process_one`, `_write_to_raw_sqlite`, `_move_to_failed`, `_cleanup_stale_sessions`) | `ds-spool/tests/parity.rs` runs the same inbox through the port (migrated and empty database) and compares every file under the spool root, every failure reason, and the raw and dual-canonical rows with what Python's ingest left (golden fixtures); also a locked database, an unusable database, session cleanup, and the writer byte for byte |
| `ds-authority` | work-order status vocabulary and transition table (with the refusal sentences), and the event-to-row replay of `business_work_orders` / `work_order_dependencies`, `business_milestones`, `business_tasks` (with project-key resolution), `business_projects`, `business_clients` and `business_design_briefs`, and the `execution.*` event projection into `execution_events`. Also the close-gate preview of a work order (`close_gates.rs`: the gates that are a pure function of the authority database, in the shape and wording of `check_close_gates(run_checks=False, read_planning_dir=False)`, plus `tasks_done`) and the artifact and provenance-envelope store (`artifacts.rs`: `business_work_order_artifacts` writer and readers, and the `wrap`/`unwrap` provenance envelope (generator, head commit sha, timestamp)). `close_exec.rs` is the executing roster (`run_gate_check` and `_evaluate_gates` with `run_checks=True, read_planning_dir=True`: the `.planning` reads, the verdict regexes, provenance staleness through a `CommitProbe`, the TEST-CHECK run through a closure the caller supplies, and the `pre|post` gate string). The advisories a close result carries (`close_advisories.rs`: the stored review verdict classified by `verdict_state` with the execution caveat and attachment pressure built on it, the residual-risk ledger read from the authority or the disk, whichever copy is newer, and the `unverified_risks` / `unverified_risks_note` keys it adds, and the criteria determinism report with `prose_only_criteria` / `criteria_coverage`). `pytext.rs` and `pyjson.rs` are the Python string and JSON behaviours the gate wording depends on (`repr`, `strip`, `splitlines`, float `repr` and `%.2f`, `json.loads` with CPython's error sentences, `json.dumps` with `ensure_ascii`) | `core/work_orders/task_status.py`, `core/work_orders/models.py`, `core/projections/{work_order,milestone,task,project,client,design_brief}_projection.py`, `core/projects/attribution.py`; `core/work_orders/{close_main,close_gates,close_shared,structural_invariants,carry_over,artifacts,artifact_envelope,verify_executor}.py`, `core/gates/{brief_currency,change_impact,spec_ratification,security_verdict}.py` | `ds-authority/tests/parity.rs` runs the same canonical events, on the same clock, through `WorkOrderProjection` and `apply_event_at` into two head-schema databases and compares every row by column and storage class plus each event's return value; every status pair is compared against `transition_refusal`. `tests/close_gates_parity.rs` seeds one head-schema database with over 200 work orders (every gate, every boundary date, malformed and well-formed verdicts, envelopes, moved work orders, structure and task counts) and compares Python's `_preview_without_running_checks`, `_read_wo_tasks` and `_check_tasks_done` against the port as whole documents, key order included, plus six degraded databases (no artifact table, no acceptance-criteria column, no brief table, no task table, no event table, a malformed event trace) and `check_structure` called directly. `tests/close_review_parity.rs` compares the close-time `independent_review` gate (both stores, staleness answered by a scripted git), `waive_stored_unreviewable_verdict`, its warning and `refresh_stale_review` with Python's, against a golden fixture; 23 hand-made mutants of `close_review.rs` were killed. `tests/close_exec_parity.rs` runs about 110 cases of every gate in the roster (both artifact stores, creation dates either side of each cutoff, scripted git answers, Unicode digits in a score, a 4,300 and a 4,301 digit score, line-ending and whitespace variants, a file that is not UTF-8, composed gate strings) through Python's `run_gate_check` / `_evaluate_gates` and the port against a golden fixture; 34 hand-made mutants of `close_exec.rs` were killed. `tests/artifacts_parity.rs` runs a scripted sequence of `set_wo_artifact` calls on a fixed clock and commit through both and compares every row by column and storage class, then every reader, and against three databases whose faults are not a stale schema (a unique index on content, a missing column, an unreadable row), where Python raises and so must the port. `tests/pytext_parity.rs` compares `repr`, `strip`, `lstrip` and `splitlines` over every Unicode scalar value, float `repr` and `%.2f` over about 4,000 doubles, `json.dumps` escaping, and `json.loads` values and error sentences over a valid and mutilated corpus. `tests/close_advisories_parity.rs` seeds one head-schema database and one `.planning` directory with about 120 work orders (every verdict state and shape of `test_execution` and `attachment_pressure`, ledgers in both stores with every spelling of their timestamps and the newest-copy rule decided by explicit file times, undecodable files, a verdict beside the ledger on either store, criteria mixes whose coverage lands on exact rounding ties) and compares `verdict_state`, the three wrappers, `read_unverified_ledger`, `unverified_risk_fields`, `_ledger_verdict_mismatch` and the criteria report with the port as whole documents, key order included, against a golden fixture (`rust/ds-authority/tools/advisories_reference.py`); 29 hand-made mutants were killed. The projection-replay tests compare against golden fixtures; the close-gate, artifact and text-helper tests still run the live Python reference. |
| `ds-checks` | the close gates that execute: TEST-CHECK (a command in the work order's project root under a wall-clock limit that kills the whole process tree, output decoded and capped as Python does, `cmd:` targets split with a port of `shlex.split`, a bare target run as `<python> -m pytest`) and SQL-CHECK (the query on a `mode=ro` connection to the authority) as `run_executable_checks`, and the `executable_ac` and `all_tests_pass` gates over their results, with Python's wording (including the delivered-state hint, which runs `git rev-parse HEAD`). `main_ci.rs` reads whether `main` is green: `main_ci_status` (the live `gh run list` read, every unknown reason and shape guard, `git merge-base --is-ancestor` for whether the failing run is in the local HEAD), `main_ci_warning`, `main_ci_blocks_close` and `project_repo_root`, with `gh` and `git` behind a `Subprocess` trait whose real implementation has `subprocess.run`'s contract (wall-clock limit, text-mode decoding, not-found / timeout / OS-error) | `core/work_orders/verify_executor.py` (`run_executable_checks`, `_run_one_test_check`, `_run_one_sql_check`, `cmd_argv`, `check_lines`), `core/work_orders/close_gates.py` (`_run_ac_gate`, the `all_tests_pass` branch of `run_gate_check`, `_delivered_state_hint`), `shlex.split`; `core/health/main_ci.py` (`main_ci_status`, `main_ci_warning`, `_gh_json`, `_local_head_includes`, `_clip`), `core/work_orders/close_main.py` (`main_ci_blocks_close`, `project_repo_root`) | `ds-checks/tests/executor_parity.rs` runs 40 SQL-CHECK expressions (every truthiness class, a blob, errors, a second statement, a bound parameter, writes refused by the read-only connection, an empty text, a missing database), `cmd:` TEST-CHECKs (exit codes, stderr, newline translation, truncation at 2,000 characters, invalid UTF-8, parse failures, a timeout), pytest node ids (pass, fail, usage error, nothing collected) and unknown kinds through Python's `run_executable_checks` (telemetry off) and the port and compares the whole `{title: [check]}` documents, key order included; `tests/gates_parity.rs` compares `_run_ac_gate` and `run_gate_check("all_tests_pass")` with the port over 19 work orders (passing, failing, more than five failing, none registered, attested, carried tasks, unaddressed, the hint with no boundary, a boundary outside a repository and one whose HEAD moved); `tests/shlex_parity.rs` compares `split` with `shlex.split` over about 300,000 strings of the characters the state machine treats specially and 60,000 random ones, error sentences included; 28 hand-made mutants of the executor, the gates and the splitter were killed; `tests/main_ci_parity.rs` runs 163 scripted scenarios (`subprocess.run` replaced by the script on the Python side, a stub `Subprocess` on the Rust side) against a golden fixture recorded from Python (`rust/ds-checks/tools/main_ci_reference.py`) and compares the whole status document, the warning text, what a close is blocked on, the class of every exception Python lets escape and the commands asked for (arguments, working directory, limit, environment), and runs the real runner against its own test binary (exit code, decoding, a kill at the limit, a missing program); 28 hand-made mutants of the status table, the reason wording, `_clip`, the truncations, the age thresholds, the force bypass and the checkout test were killed |
| `ds-doors` | the work-order lifecycle doors that validate, emit a canonical event through `ds-events`/`ds-spool` and apply the row change the way Python does: `work-order start` (context artifact, delivery boundary, `work_order.started`, the in_progress write), `task-start` (`task.started`) and `task-done` (`task.completed`, projection tick, read-back, commit ownership, delivery-boundary end), and the authoring doors `work-order create` (`work_order.created`) and `add-task` / `create_task` (`task.created`) with the admission rules of `core/work_orders/admission.py` (executable-criterion floor and its project-root TEST-CHECK lookup, boundary and duplicate checks, declared reasons) and the unverified-claims advisory note. `work-order close` (`close.rs`: the sequence `close_work_order` runs the gates in, the boundary stamp and ownership claim before anything is graded, the compare-and-set write of `closed`, `work_order.closed`, the per-check `validation.result_recorded` telemetry, the next work order or the finished milestone, and the document and standard-error lines `_work_order_close` prints), built from the pieces in `ds-authority` (`close_exec`, `close_review`, `close_advisories`, `close_gates`) and `ds-checks` (`executable_ac`, `all_tests_pass`, `main_ci`). Also the two reads the close gates make of the world: `probe.rs` (`GitProbe`, the `CommitProbe` that answers `wo_commits_after` by resolving the work order's project root and running `git log <sha>..HEAD --grep` per pattern) and `symptom.rs` (`check_originating_symptom`, `symptom_has_executable_check`, `symptom_check_detail`). The clock and ids are injected so a test pins them | `core/work_orders/{mutations,admission,boundary,start_main,start_brief,start_context,start_shared,delivery_boundary,range_attribution,project_roots,artifact_envelope}.py` (`wo_commits_after` is in `artifact_envelope`), `core/work_orders/close_gates.py` (`_check_originating_symptom`, `symptom_has_executable_check`, `symptom_check_detail`), `core/work_orders/verify_git.py` (`_collect_git_commits`, as far as it is ported), `core/gates/unverified_claims.py`, `interfaces/cli/commands/work_order_{lifecycle,tasks,query}.py`, `canonical/events/envelope.py`, `spool/writer.py` | `ds-doors/tests/close_parity.rs` runs `close` through the Python CLI wrapper and the port on the same seeded home (20 tests, 16 of them against golden fixtures: next work order and milestone completion, every phase, every gate that blocks, the stored verdict in each state under both review paths, a stale verdict in a real repository, escalation, the originating symptom, a red main in the project's checkout and in another one, the advisories, the boundary and ownership stamps, a completion still in the spool, the telemetry of every check), plus the refusals asserted on their own and compares after every close the documents, standard error, exit code, the rows of seven tables, the spool and the commands `gh` and `git` were asked (`gh` scripted on both sides), against golden fixtures; 46 hand-made mutants of `close.rs` were run and 44 killed; the two survivors are the fallback text `end stamp failed` (the boundary writer always supplies a reason) and the lost compare-and-set (a phase that changes between the check and the write, which no scenario can stage). `ds-doors/tests/doors_parity.rs` seeds a fresh home, runs scripted door sequences on a pinned clock and ids (`rust/ds-doors/tools/door_reference.py` runs the same scenario through the Python doors), and compares after every door the printed documents, stderr, exit code, the rows of seven tables and the spool, against golden fixtures. Scenarios: tasks with no repository, start variants (missing, terminal, blocked by a dependency, out of sequence, resumed, structure exceptions), and a git repository with and without a registered project path (delivery boundary, commit ownership, boundary end); work order creation (every refusal, the composed module boundary, the 59 and 60 character floor, an unverified claim); and add-task admission (criterion, declared reason at 19 and 20 characters, unrunnable and `cmd:` targets, duplicate title and shared criterion, boundary inside and outside, unverified claims, an unprojected work order). `tests/probe_parity.rs` and `tests/symptom_parity.rs` build real git repositories on both sides (a fixed identity and dates, so equal messages give equal hashes) and compare `wo_commits_after` (each pattern, a commit found by several, titles with regex characters, padding and non-ASCII text, an unknown sha, a missing or repository-less project path, a container of one repository and of two) and the three symptom functions (SQL-CHECK truthiness of every type and its errors, TEST-CHECK pass and fail and unparseable, unknown and malformed kinds, line order, Python's line separators, an unopenable authority, tables, a commit that names the work order, a branch named for it) against golden fixtures through `rust/ds-doors/tools/read_reference.py`; 32 hand-made mutants of the two modules were killed (two more were equivalent: the `Work-Order:` trailer pattern only finds commits the full-id pattern already found). `tests/reference_harness.rs` checks the Python reference script itself: it runs without the DuckDB analytics store (the projection tick is fail-open without it and its answers are not compared), because on Windows DuckDB's progress bar, written to a standard-output handle the script had closed with `dup2`, landed in whichever file the process opened next (`studio.db` or its WAL) and made the reference fail with `database disk image is malformed` or answer differently under load; the script no longer redirects fd 1 and fails loudly if anything opens the store. `ds-cli/tests/lifecycle_doors.rs` checks the command line surface. `ds-rs usage record` and `ds-rs gate record` (`usage.rs`, `gate.rs`): the session usage report (`token.consumed`, priced from the generated copy of `CLAUDE_MODEL_PRICING`) and the session gate report (`session.gate.summary`), each validated with Python's sentences (exit 2), written to the spool under the report token and ingested. `tests/telemetry_parity.rs` runs 6 scenarios (111 steps) through Python's `cmd_usage_record` / `cmd_gate_record` (`rust/ds-doors/tools/telemetry_reference.py`) and the port against golden fixtures and compares after every step what was printed, the exit code, both canonical event tables column by column, the row count of every other table and the text of every spool file: length limits at both edges, control characters and Unicode whitespace at either end, validation order, model names (date suffix with Unicode digits, case, a Kelvin sign), unpriced models, costs that Python spells `3e-05`, rounding ties (`round(0.0078125, 6)`), `i64::MAX` counts, a retried report, every decision shape and refusal; 36 hand-made mutants of the two modules and of the float spelling were killed (two survivors are equivalent: the `unspecified` and `unknown` model sentinels also have no rate, so removing the check changes nothing). The port declines before writing: a report token that is not a plain file name (Python writes `<spool>/spool/<token>.json`, so `../x` leaves the spool), a count above `i64::MAX`, a decision text nested past 100 levels or holding an integer of more than 4,000 digits (Python raises a `RecursionError` / `ValueError` traceback there) and an authority that does not exist. `ds-events` now writes a float as Python's `repr` (`3e-05`, `1e+16`), cross-checked against `ds-authority`'s `repr_float` over 20,000 random doubles. `ds-cli/tests/usage_gate_cli.rs` checks the flags, output streams and exit codes |
| `ds-cmds` | the small self-contained `ds` command groups with Python's exact argparse contract and output: `config show|set`, `diagnostics list|clear`, `escalation list|status|resolve`, `status`, `restore-check`, `backup` (the plan), `files list|read|write|add` (`args.rs` is the strict argument reader: anything argparse would interpret is declined, `pyout.rs` is `json.dumps`/`print` over the stored-document value type). Reached through `ds-rs ds ...` (`CUTOVER.md`, `ROUTED_ARGS`) | `interfaces/cli/commands/{config,diagnostics}.py`, `interfaces/cli/ds_escalation.py` over `core/work_orders/escalation.py`, `core/installed_runtime.py` | `ds-cmds/tests/cli_parity.rs` runs scenarios (seeds, then `ds` lines) through the port and compares stdout, stderr, exit code and what each line left in the home (tables, spool, diagnostics, files.db) with the real Python CLI recorded into golden fixtures (a documented normalizer hides only the home path, CRLF, timestamps, uuids, the first eight characters of a uuid in the ID column of `files list` and the order of the `cleared` list of `diagnostics clear`, which Python takes from the directory enumeration order of each filesystem; fixtures are stored normalized so they are the same on every platform); lines the port must decline are asserted to be declined; 16 hand mutants of the port were killed |
| `ds-queries` | the read-only `ds` commands, printed byte for byte as Python prints them (`json.dumps(indent=2)` in text mode, CRLF on Windows): `work-order list`, `work-order tasks` and `task list`, `work-order show ID`, `project list|status|next`, `milestone list`, `client list|show`, `profile list|show`, `design-brief show`. The argparse subset they accept, the home and database Python would resolve, and the migration state Python's `_connect` would first change are all gates that decline (exit 78) rather than answer differently | `core/work_orders/queries.py`, `interfaces/cli/commands/work_order_*.py`, `interfaces/cli/ds_route.py` | `ds-queries/tests/parity.rs` and `parity_projects.rs` compare each line with a golden recording of `ds --home H ...` on a seeded authority; `tests/install_checks/test_ds_rust_query_routing.py` runs both implementations on identical homes |
| `ds-install` | the installed-runtime commands that need no Python. `update` (the installed-version marker against `VERSION`, never the stamping) and `repair` (the plan) in `runtime.rs`, as `interfaces/cli/commands/system_health.py` does them; the activation step of `ds self-install` in `app.rs` (switch `app/current`, record `app/previous`, stamp `installed-version`), the file-reading checks of `ds doctor` in `doctor.rs` (failed events, stray databases, the dispatcher hook and its retirement, version currency), a library with no route (`CUTOVER.md`); `backup` (plan and `--execute`) and `restore-check` / `restore` (dry run, refusal, `--execute` with the pre-restore backup, sidecar clearing) over a home's `state/studio.db` and `files.db`, as `core/installed_productization_backup.py` does them: `shutil.copy2` semantics (bytes, permission bits, access and modification times), `Path.write_text` for the manifest (CRLF on Windows), `Path.resolve()` for every printed path (`pypath.rs`: a spelling Python resolves differently, such as a `..` after a link or a UNC path on Windows, is declined), `json.dumps(indent=2, sort_keys=True)` (`pyfmt.rs`), the clock a parameter. The manifest's `schema_version` is the newest migration the binary was built with (`build.rs`). Where Python would raise part-way (an authority path that is a directory, a sidecar that is a directory, a restore over itself) the port declines before writing anything | `core/installed_productization_backup.py` | `ds-install/tests/parity.rs` runs 21 scenarios of steps (backup plan and execute into default, absolute, relative and empty directories, unicode homes, restore-check in every state, restore dry run, refusal, force, execute with stale sidecars, a chosen pre-restore directory, only `files.db`, no state directory, and the cases Python raises on) through Python with `datetime.now` pinned (`rust/ds-install/tools/backup_reference.py`, recorded into `tests/golden/` by `rust/tools/regen-golden.sh`) and through the port, and compares every document and the whole tree left behind (paths, sizes, modification times, contents, the manifest field by field); where Python raises the port must decline and have written nothing. 24 hand mutants of the port were run: 23 killed, one (`copy2` dropping the times) is equivalent on Windows, where `fs::copy` already carries them, and is killed by the modification-time comparison on POSIX only (UNVERIFIED locally). The `ds-cmds` argument layer over it had 8 more: 7 killed, one equivalent. `tests/install_checks/test_ds_rust_routing_install.py` runs the commands through both implementations on one directory. `ds-install/tests/runtime_parity.rs` runs 19 scenarios of `update` and `repair` (already current, CRLF marker, drift, no marker, missing, empty or directory `VERSION`, Unicode white space, the declined stamp path, a control separator, a marker that is not UTF-8) against `rust/ds-install/tools/runtime_reference.py`; 18 hand mutants of the library and the argument layer were killed. `ds-install/tests/doctor_parity.rs` runs 139 scenarios of the doctor checks against `rust/ds-install/tools/doctor_reference.py`; 42 hand mutants of `doctor.rs` were run, the survivors got scenarios that kill them (re-run: killed), and two are equivalent (the missing-directory short cut of `failed_events`, and a string where a list of entries is expected, which both answer `false`). Whether a hook command is Studio's is `studio_hook.rs` (`core/health/studio_hook_command.py` is the reference), reading the table `core/health/studio_hook_targets.json`; `ds-install/tests/studio_hook_cases.rs` runs the list of hook commands and answers in `tests/unit/health/studio_hook_cases.json` that the Python test runs, and 14 hand mutants of it and of the retirement were killed |
| `ds-projections` | the projection engine: cursor-based dispatch of canonical events to the six projections `ds-authority` implements (in `sync_tick` order), the retry queue with exponential backoff, the dead letter, and full rebuild | `core/projections/framework*.py` | `ds-projections/tests/parity.rs` runs a 15-step plan of event inserts, engine cycles and rebuilds through the port on a fixed clock per step and compares each step's results plus every engine and projection table with what the Python `ProjectionEngine` did (golden fixture `engine`); the six declarations (types, tables, retry policy) are compared too (`declarations`) |
| `ds-cli` | one clap command line over the crates above (and `ds-rs ds ...`, the Python `ds` invocations the launcher may route to Rust; see `CUTOVER.md`): `db` (`migrate`, `schema-version`, `schema-dump`, `rollback`), `events`, `spool`, `projections`, `work-order` (`gates`, `tasks-done`, `run-checks`, `artifact get|list|set`), `ast`, `repo-map`, `context`, `egress` (it replaces the three hand-parsed binaries the crates used to carry) | `ds` CLI surface, in part | `ds-cli/tests/smoke.rs` migrates a database, spools three events, ingests, projects (including a retry), queries, submits an invalid event, rebuilds and checks an error exit, with no Python. `ds-cli/tests/release_flow.rs` is a verified-run style flow with an environment that has no `PATH` and no `DS_PYTHON`: a project, a work order and two tasks with executable acceptance criteria arrive as spooled events, are ingested and projected, queried, and then `work-order tasks-done`, `gates` (the preview runs nothing) and `run-checks` (executes a command and a query, writes nothing, and reports a failing command as failing) answer for them; it also reads the workspace `Cargo.toml` so the release profile cannot lose `strip` or fat LTO. CI runs `smoke`, `release_flow` and `run_checks` against the stripped release build too. `ds-rs ds` answers six flag-free local reads besides `spool ingest` (`pulse`, `grader profiles`, `eval baseline`, `mcp token`, `mcp client list`, `verified-run capabilities`; `src/compat/`, against `interfaces/cli/commands/{pulse,grader,eval,mcp,verified_run}.py`, `config/grader_profiles.py`, `core/eval/baseline.py`, `integrations/mcp/auth.py`): `ds-cli/tests/local_reads_parity.rs` runs 85 home states through the binary and compares stdout, exit code and everything left in the home with the answers Python gave (golden fixtures recorded by `rust/ds-cli/tools/ds_reference.py`), including each case where the port must decline before printing or writing; `compat/pulse.rs` checks its ISO-time reader against `datetime.fromisoformat` over a boundary corpus (`rust/ds-cli/tools/iso_micros_reference.py`); the byte-for-byte comparison with live Python, line endings included, is `tests/install_checks/test_ds_rust_routing_local_reads.py` |
| `ds-native` | contained execution: a command under a wall-clock limit and a memory limit, with its output captured and capped, and no process left alive when it ends. Windows uses a Job Object (the child starts suspended, joins the job, then resumes, so it cannot spawn first); Unix uses a session of its own, `RLIMIT_AS` and a group kill | none: new for the verified-run harness, whose `isolation.py` is clone-based | `ds-native/tests/contain.rs` runs real processes (the test binary re-executes itself as the child): exit code, kill at the limit, a grandchild killed with its parent, an orphan killed after a normal exit, output cap with a chatty child, memory limit (not macOS, whose kernel ignores `RLIMIT_AS`). The same crate reads source with tree-sitter: `ast` lists the functions of a Python, JavaScript, TypeScript or Rust file (qualified names, lines, parameters, three hashes that ignore what does not change behaviour), scores structural similarity and diffs two versions (added, removed, changed, renamed, docs-only), and `repo_map` walks a tree honouring `.gitignore` with a per-file cache. `context` builds a bounded packet for one function from the map: its source, the definitions of the names it calls (every candidate when two functions share a name; names defined nowhere are listed bare), and its callers, each part capped and reporting how much it left out | `core/verified_runs/pyfunctions.py` (Python; the other languages are new) | `ast_units.rs` (per-language cases, a table of 20 Python pairs validated against `pyfunctions`), `ast_parity.rs` (every tracked Python file outside `tests/`: the same functions, lines and parameters, and the same duplicate groups as `pyfunctions`; hashes are not byte-equal because the trees are tree-sitter's, so what is compared is which functions are the same), `repo_map.rs` (ignore rules, errors listed not dropped, cache hit, miss by time, miss by size, corrupt cache), `context_perf.rs` (the "context packet in under 50 ms" claim over a 120-file, 1,200-function fixture: a second pass analyses no file, a warm packet is at least twice as fast as a cold one, and it is under a ceiling of 20 times the target; measured in a debug build on Windows: warm 21 ms, cold 368 ms, in a release build warm 8 ms, cold 110 ms; `DS_PERF_STRICT=1` enforces the 50 ms itself). `egress` is a forward proxy for a contained process: only listed hosts and ports, never a loopback or private address (checked on the address it connects to, so a name that resolves differently the second time cannot get past), `CONNECT` tunnels traced by host, port and bytes, plain HTTP traced by method, host, path without its query and status; no header value or query string reaches the trace | none: new for the verified-run harness | `tests/egress.rs` against real sockets (forwarding, body, refusal never contacts the origin, port list, 15 private ranges, tunnel byte counts, malformed / oversized / chunked requests, secrets absent from the trace, connection limit, stop), 44 hand-made mutants of the policy and parser all killed |
| `ds-analytics` | the DuckDB analytics store: its schema (rollup tables, `events_fact`, the read-model views, the pricing reference) `derive_events_fact` from the SQLite dual canonical events, and `run_aggregation` (the rollups from `studio.db`) | `core/analytics/duckdb_store.py`, `core/analytics/aggregate_metrics.py` | `ds-analytics/tests/parity.rs` runs one scripted history (including a malformed trace, column-over-trace precedence, a late older event, a deleted event and a rebuild) through the port and compares every fact row and every view as text after each derive with what Python left (golden fixture `events_fact`); `analytics_ddl.json` is regenerated from Python and compared in `DS_GOLDEN=check`; the native-store header check is compared on five files (`native_store_check`); `ds-analytics/tests/aggregate.rs` runs `run_aggregation` in five scenarios (a second run over changed data, an empty source, a missing source table, a constraint violation, an unreadable source) and compares the summary and every rollup table with Python's (`aggregate_*` fixtures); `analytics_outputs_match_the_frozen_goldens` freezes what the store answers (cost by day, project, model and work order; sessions; hook health; validation failures; event volume), over the scripted history and over a seeded synthetic one that spells every count every way a payload can (`viz_scripted`, `viz_synthetic` fixtures), and compares the port after every derive |
| `ds-kernel-scan` | the source reader of the kernel dependency check (`core/gates/kernel_dependencies.py`): parses every file of a kernel crate with `syn` and reports the crates it names, which of `fs`, `net`, `process` and `unsafe` it uses, and what it refuses to read (a macro it has no grammar for, `#[path]`, `include!`, an `extern` block, a glob of `libc`). A build-time tool, not a port and not a kernel dependency: the gate builds it, no kernel crate depends on it, and its own closure is pinned in the policy as a `role: tool` crate | none: it replaced a Python text scan of the Rust source, which is removed | `ds-kernel-scan/tests/planted.rs` and `tests/unit/test_kernel_dependency_policy.py` run the same table of planted sources, `ds-kernel-scan/tests/planted.txt`, through the library and through the built program |

## Use

```text
cd rust
cargo test                       # unit tests, plus parity when a Python >= 3.11 can import `core`
cargo run -p ds-cli -- db migrate --db /tmp/studio.db --migrations ../core/event_store/migrations
cargo run -p ds-cli -- db schema-dump --db /tmp/studio.db
cargo run -p ds-cli -- db rollback --db /tmp/studio.db --to 160 --confirm-schema-rollback   # revert 161..163
cargo run -p ds-cli -- spool write --root /tmp/spool event.json
cargo run -p ds-cli -- spool ingest --root /tmp/spool --db /tmp/studio.db
cargo run -p ds-cli -- projections run --db /tmp/studio.db
cargo run -p ds-cli -- events query --db /tmp/studio.db --type 'client.%'
cargo run -p ds-cli -- work-order gates --db /tmp/studio.db <work-order-id>   # read-only preview
cargo run -p ds-cli -- work-order tasks-done --db /tmp/studio.db <work-order-id>
cargo run -p ds-cli -- work-order artifact get --db /tmp/studio.db <work-order-id> security_scan
cargo run -p ds-cli -- work-order run-checks --db /tmp/studio.db --project-root . <work-order-id>   # EXECUTES the checks
cargo run -p ds-cli -- work-order run-checks --db /tmp/studio.db --gate executable_ac <work-order-id>
cargo build --release -p ds-cli  # lto, stripped: target/release/ds-rs
```

`DS_PYTHON` selects the interpreter the live-Python parity tests use (the close-gate, artifact and
text-helper tests of `ds-authority`, and the `ds-checks` tests other than main CI). Without one, they print
why they skipped and pass, so a machine with only a Rust toolchain can still run `cargo test`. The
`ds-events`, `ds-spool`, `ds-store`, `ds-projections` and `ds-analytics` parity tests need no Python at all.

## Golden fixtures

The parity tests of `ds-events`, `ds-spool`, `ds-store`, `ds-projections`, `ds-analytics`, `ds-queries` and (mostly) `ds-authority` and `ds-doors` compare the port to answers
recorded once from the Python reference and committed under each crate's `tests/golden/`, not to
a live interpreter, so the Python modules can be removed without taking the tests with them. The
`ds-golden` crate holds the mechanism: a fixture stores the answer and a digest of the inputs
it was recorded for, so a scenario edited without re-recording fails loudly instead of
comparing against an old answer, and a changed Rust output fails the comparison naming the
first path that differs.

```text
cargo test -p ds-events -p ds-spool -p ds-authority -p ds-doors -p ds-cmds -p ds-queries -p ds-store -p ds-projections -p ds-analytics -p ds-install   # replay: reads the fixtures, no Python
rust/tools/regen-golden.sh                            # record: run the Python reference, rewrite the fixtures
rust/tools/regen-golden.sh check                      # fail if a committed fixture differs from the live reference
```

Re-record when a scenario changes (the digest check tells you) or when the Python behaviour
changes on purpose, and review the fixture diff. CI runs `check` while the Python modules exist.

A test gives the same answer in any developer shell. `ds_golden::hermetic` starts every process a
test runs (`hermetic::command`) without the inherited `DS_*`, `GIT_*`, `DREAM_STUDIO_*` and
`CLAUDE*` variables, removes them from the test process too, and answers the few inputs a run may
be given on purpose (`DS_PYTHON`, `DS_GOLDEN`, `DS_CLI_BIN` ...; each is listed with its reason in
`hermetic::INPUTS`) through `hermetic::input`. `ds-native` includes the same source by path
because it depends on no other workspace crate, which is why the helper's own tests are an
integration test of `ds-golden` (`ds-golden/tests/hermetic.rs`) and not a `#[cfg(test)]` module that
every `ds-native` test binary would run again. `tests/unit/test_rust_tests_clean_env.py` fails the build
when any compilation unit a test can be in (`tests/`, `examples/`, `benches/`, `build.rs`, `src/` code
under `cfg(test)` or `#[test]`, doctests) starts a process or reads one of those variables without it,
in any spelling: an import, an alias, a type alias, a qualified path, `env!`/`option_env!`. A direct use
that is deliberate is listed there with a count, so a second one beside it fails.
The generated tables the port reads (`routes.json`, `required_keys.json`, `analytics_ddl.json` and
`ds-doors/pricing.json`, the copy of `CLAUDE_MODEL_PRICING` that both `ds-doors` and `ds-analytics` price
from) are regenerated by the same script and compared in `check`.

What a fixture may not hold: a wall-clock reading, a temp path, or text that differs by platform. Where
the reference produces one, the test replaces it with a marker on BOTH sides and checks first that it
was what it should be. The ones that exist: the analytics store's `last_aggregated_at` stamp and
`source_db` label (checked to be the scenario's own `studio.db`), the rollback test's database-default
timestamps and `_schema_version.applied_at` (the recorded database and the port's were built at different
times), and the double quotes in the aggregation summary's text (DuckDB's wording of one constraint message depends on its version: `finding_rollups.day` in 1.5, `finding_rollups."day"` in 2.0; the recording holds the unquoted text and both sides are compared unquoted, so the fixture is the same whichever DuckDB records or checks it; recorded and checked here under both 1.5.5 and 2.0.1, the version `requirements-dev.txt` installs in CI). Library error wording elsewhere (SQLite's `no such table: ...`, `unable to open database file`) has been stable and is compared as is. A DuckDB reference
script must not redirect file descriptor 1 (the progress bar then writes into the database); the
recording harness captures stdout through a pipe instead.

## What `ds-store` does not do yet

It ports the schema contract, not the policy around it. Not ported, and still Python's job:
the live-authority guards (released-version gate, pre-migration backup, refusing to create
an authority where one was lost) and the partial-fixture error tolerance for databases that
predate the 142 baseline. The crate's module documentation lists the exact differences.

The rollback runner is new, not a port: Python ships the reverse files and a gate that they exist
(`core/gates/migration_rollback_pairing.py`) and nothing that applies them. `rollback_to` reverts
every applied version above a target, newest first, in one transaction (a failing file leaves the
database as it was), deletes each `_schema_version` row, owns `PRAGMA foreign_keys` for the run and
refuses to commit a new foreign-key violation. It refuses before touching anything when a version
to revert has no reverse file (reverses exist from 154, so nothing rolls back past 153), has two,
or when the database is newer than, or unknown to, the forward migrations. `ds-rs db rollback`
additionally needs `--confirm-schema-rollback` and refuses a database that does not exist, is not
a migrated authority, is the installed authority (`DREAM_STUDIO_DB_PATH`,
`$DREAM_STUDIO_HOME/state/studio.db`, `~/.dream-studio/state/studio.db`) or has a write-ahead log
(another process may have it open); there is no override, roll back a copy. It takes no backup.
Rolling back discards what a reverse drops (data in dropped tables and columns; the 154 reverse
drops `impact_affirmation` artifacts). Applying every reverse file from the head found one that did
not restore the schema: the 163 reverse recreated the dropped tables without their nine indexes
(fixed in the same change); the rest restore exactly the schema of the version below, apart from the
quoting SQLite writes into a renamed table's stored SQL.

## What `ds-events` does not do yet

It ports the dual-canonical writer, the `canonical_events` reader and `EventValidator.validate`
(`validator.rs`), and `EventStore.write_event` puts the validator in front of the writer and emits
`event.validation.failed` (`store.rs`; the Python log call is a no-op). The failure event's `errors`
list carries the validator's wording, which differs for schema failures. `ds-events/README.md`
lists the deliberate differences.

## What `ds-authority` does not do yet

It ports the work-order, milestone, task, project, client and design-brief projections, the
transition table, the non-executing close-gate preview, the artifact store and the close advisories (`close_advisories.rs`). The advisories do not port `merge_readiness()` or the report-only continuation, refuse a ledger timestamp that `datetime.fromisoformat` accepts outside the extended `YYYY-MM-DD[T..]` form (basic format, week dates) and a JSON integer wider than 64 bits or a NaN in a stored verdict or ledger (they cannot be written back as the same number), and word an `OSError` on reading a ledger file as Rust does (a bad byte in a file reads as Python's `UnicodeDecodeError`, exactly). A value Python
could bind but that is not text where an id is expected (an integer `work_order_id`) is refused
with an error instead of stored, and event timestamps are not validated. A dict or list used as a
column value is refused before binding, where Python's sqlite3 raises `ProgrammingError`; the
parity harness treats the two as the same refusal.

### Lifecycle doors (`ds-doors`)

`ds-rs work-order start|task-start|task-done|create|add-task|close --db FILE ...` write to the authority they are
given. The native command takes `--db`; the `ds` command (`ds [--home H] work-order start|task-start|task-done|create|add-task|close`)
is `ds-rs ds`, routed by `ds_route.ROUTED_WITH_ARGUMENTS` and `compat_work_order.rs`, and compared byte for
byte with Python by `tests/install_checks/test_ds_rust_work_order_routing.py` (`rust/CUTOVER.md`, "Appendix:
lifecycle doors"). Not ported, refused with nothing written (the `ds` command exits 78 and Python answers):
`--checkout` and the implicit bound start (a run from another checkout of the registered
repository), a work order type that is not one of the ten built-ins (pack manifests are not
read), a locked design brief with a design system (the catalog is not read), and the interactive
y/N prompt for a UI work order with no brief when standard input is a terminal. Differences that
remain: the active-task pointer is cleared in `ds_config` only, not in the legacy JSON file; the
DuckDB `events_fact` mirror is not refreshed after the projection tick; the wording of an event
write error that is neither a `ValueError` nor an `OSError` is a guess; and the Windows path
normalisation is exercised only on Windows. `create` and `add-task` additionally refuse a work order type that is not a built-in (the declared set includes pack manifests, which are not read) and `add-task --scaffold-test` (it writes a test file).

`ds-rs work-order close` is the whole close of a work order that needs nobody's judgment: it evaluates the full gate roster (the type's pre and post gates, the default-on independent review, the acceptance criteria run as `executable_ac`, the originating symptom, `tasks_done`, the structural invariants with a recorded exception, the change-impact affirmation, the escalation rule, a red `main`), writes `closed` only from a closeable phase, emits `work_order.closed` and names the next work order or the finished milestone, with Python's documents, key order and standard-error lines. `ds [--home H] work-order close W` routes to it when the router hands over its interpreter (`rust/CUTOVER.md`, "Appendix: lifecycle doors"). It REFUSES, with nothing written and a message naming the Python `ds`: `--force`, `--owner-answer`, `--skip-verify`, `--accept-structure` and `--message` (each waives or records something the port does not carry); a work order bound to a checkout; a work order type that is not a built-in (whether it is exempt from review is in a pack manifest); a work order whose type needs an independent review and that has no stored verdict, in the authority or under `.planning`, because Python would run the LLM graders inline (run `ds work-order verify` first); and an originating symptom whose check detail would search a commit diff (Python condenses it with `ast`). Differences that remain: a stale stored verdict is not refreshed (re-verifying is an LLM run), so Python's "verdict is stale" failure stands, which is also what Python prints when its own refresh raises; the report-only continuation and `waive_unreviewable_review` are not ported because they only act after an inline verify or under `--skip-verify`; the advisory `main_ci` read is of the Dream Studio checkout (`--source-root`) where the blocking read is of the project's (Python does the same, and the two can disagree); and the opt-in `main_ci` cache is not read (a close reads live). The `.planning` directory is `--planning-root` or `./.planning`, as in Python. Python logs a warning to stderr when a projection fails (a task filed for a work order that does not exist fails on the foreign key); the port's engine records the failure in the dead-letter and retry tables as Python does but does not log it, so that case is not in a fixture. Python decides whether to ask the y/N question with
`sys.stdin.isatty()`, which Windows answers true for the NUL device, so that case is not
recorded in a fixture.

### Routed `ds work-order` commands (`status.rs`, `ordering.rs`, `delete.rs`, `impact.rs`, `ds-cli` `compat_wo.rs`)

`delete`, `affirm-impact` and `artifact` are routed the same way (`CUTOVER.md`, "Routed: delete, affirm-impact and
artifact"; parity `ds-doors/tests/operator_parity.rs`).

`block`, `unblock`, `review`, `pushed`, `ci-failed`, `set-order`, `add-dep` and `remove-dep` are the
commands whose document carries no id or timestamp, so the router's byte-for-byte comparison covers
them: `ds-rs ds [--home H] work-order COMMAND ...` answers them as Python does and is on `ROUTED`
(`CUTOVER.md`, "Routed: work-order status and ordering"). The doors (`ds-doors`: `status::block_work_order`,
`unblock_work_order`, `advance_work_order`; `ordering::set_sequence_order`, `add_dependency`,
`remove_dependency`) write the row first and spool the event after, with no projection tick, as
`core/work_orders/{mutations,ordering}.py` do. `ds-doors/tests/status_parity.rs` runs three scenarios
(every phase, both outcomes of each command, an apostrophe in an id, an empty reason and note, a
block recorded before migration 158) through the Python CLI wrappers and the port on a pinned clock
and compares after every step the document, exit code, the rows of seven tables and the spool, against
golden fixtures; 24 hand-made mutants of the doors and the command-line layer were run, 23 killed and
one equivalent (the integer check's sign test sits behind the dash check). The layer in front
(`ds-cli/src/wo_args.rs` and `compat_wo.rs`, over the parser and the migration gate shared with the
reads in `ds-queries`) accepts only spellings whose meaning is the same in argparse and declines
everything else with exit 78 before the authority is opened.

### Authority doors (`ds-doors`, routed)

`ds-doors` also answers thirty leaf commands of `ds project`, `client`, `milestone`, `profile`,
`design-brief` and `task` (`ds_doors::cli::answer`), and `ds-rs ds` routes the 22 that are not reads `ds-queries` owns (`cli::READS_ROUTED_ELSEWHERE`: `client list|show`, `profile list|show`, `project list|status`, `milestone list`, `design-brief show`; no verb is on two routes): the command line is
parsed with an exact-spelling subset of argparse, anything else is declined (exit 78) before a read
or a write, and so is an authority that is not at schema 164 (`HEAD_SCHEMA`). Parity is
golden-fixture based, `tests/authority_parity.rs` against `tests/golden/authority_*.json`, recorded
from Python by `rust/ds-doors/tools/door_reference.py` (door `ds`); `tests/cli_grammar.rs` covers what is declined.
The classification of every leaf command, what each decline is for and what differs is in
`rust/CUTOVER.md`, "Appendix: authority doors". Not ported: `project start|state|fit-check|
discover|bulk-onboard|readiness|standards`, `client fit-check|cost|backfill-events`, `milestone
status` and `close` without `--message`, `design-brief reviewed-no-change`, `prd`.

### Close gates

Ported means: a parity test compares Python's verdict with the port's on the same database, and
every mutant of the port that changes a verdict is caught by it (the mutation run is described in
the pull request that added the module). The port is the preview, not the close: it never runs a
command, reads a file, calls git or the network, or writes an event.

| Gate | Status |
|---|---|
| `design_brief_locked`, including the brief-currency rule | ported |
| `api_contract_exists`, `api_contract_and_security_review` (ratification date cutoff, status parse) | ported |
| `security_scan` (BLOCKED detection) | ported |
| `independent_review` (verdict shape, unreviewable, score line, objection, execution note, gap work orders) | ported |
| `independent_review` as a close evaluates it (`close_review.rs`): authority then `.planning` copy, provenance staleness through a `CommitProbe` (git is the caller's), the stale-verdict refresh (`refresh_stale_review`, with the re-verify a closure the caller supplies) and the stored-UNREVIEWABLE waiver with its warning | ported; compared with Python by `tests/close_review_parity.rs` (git scripted). `waive_unreviewable_review` (what `--skip-verify` does) is not ported: the Rust close refuses `--skip-verify` |
| `all_tests_pass` | ported as the preview: `not_run` while TEST-CHECKs are registered, failure when none are; executed in `ds-checks` |
| `executable_ac` | ported as the preview: the checks are parsed (`TEST-CHECK`, `SQL-CHECK`, unknown kinds fail closed), carried-over tasks excluded, operator attestation honoured; none is executed. Executed in `ds-checks` |
| `change_impact_affirmed`, `structural_invariants` (with the recorded exception), `phase`, `tasks_done`, the checkout-binding note | ported |
| unknown gate name | ported (fails closed) |
| TEST-CHECK execution | ported in `ds-checks` (see "What `ds-checks` does not do yet"); the preview here still reports `not_run`, as Python's own preview does |
| the originating-symptom re-run | ported in `ds-doors` (`symptom.rs`): SQL-CHECK on a read-only connection, TEST-CHECK through `ds-checks`, an unknown kind refused, prose passed. `symptom_check_detail` is ported except `diff_related` where the work order has commits and a table to look for: Python searches a diff that `diff_condense` has rewritten using `ast`, which no other parser reproduces, so the port returns `Unsupported` there instead of guessing. A SQL-CHECK that returns a blob reports the blob's `repr` as text (Python's `bytes` cannot be printed as JSON) |
| SQL-CHECK execution | ported in `ds-checks` (read-only connection, no other rule, as Python); the preview here still reports `not_run`, as Python's own preview does: it hands a read-only caller a query oracle |
| provenance staleness (`wo_commits_after`) | ported in `ds-doors` (`probe.rs`, `GitProbe`: `git log <sha>..HEAD --fixed-strings --grep` for the id, its first eight characters, the `Work-Order:` trailer and the title token, `null` when git cannot answer). A work order bound to a checkout has no resolvable root in this port, so `GitProbe::supported` refuses it: `provenance_staleness` reads "cannot tell" as fresh, so a door must not run the gates for such a work order; the "not checked" note is ported |
| delivered-state hint on an unaddressed `all_tests_pass` | ported in `ds-checks` (`git rev-parse HEAD`, 10 s limit) |
| `spec_approved`, `design_critique`, `game_validate`, `anti_slop_passed`, `independent_review_passed`, and the executing roster as a whole (`close_exec.rs`: `run_gate_check` and `evaluate_gates` with the `.planning` reads on) | ported; compared with Python by `tests/close_exec_parity.rs` (git scripted, the TEST-CHECK run a scripted closure). Not ported: the empty branch of `design_critique` (unreachable in Python) and a score digit outside Unicode 15's decimal digits (the port refuses). A text the port reads is read as Python's text mode does (`\r\n` and `\r` become `\n`) and a file that is not UTF-8 is an error on both sides. The preview (`not_run` with no project directory) is unchanged |
| `main_ci_blocks_close` | ported in `ds-checks::main_ci` as a function over a `Subprocess` trait, called by `ds-rs work-order close`; the opt-in status cache is not ported (a close reads live) |
| `merge_readiness.verdict_state`, `work_order_execution_caveat`, `work_order_attachment_pressure`; the residual-risk ledger (`read_unverified_ledger`, `_ledger_verdict_mismatch`) and the `unverified_risks*` result keys; `acceptance_criteria_determinism` and the `prose_only_criteria` / `criteria_coverage` keys | ported (`close_advisories.rs`) and called by `ds-rs work-order close` |
| the report-only continuation (`close_continuation._apply_report_only_continuation`) | not ported, and not needed: it only fires after an inline `verify`, which the Rust close refuses to run |
| `merge_readiness()` (branch to work order lookup and its advice) | not ported: a merge check, not part of a close |
| `verify_work_order` (the LLM grader) | not ported: not a function of the database. `close_work_order` is ported as `ds-doors::close`, which refuses where Python would run the grader |
| the staling-type list from pack manifests (`design_brief_staling_types`) | not ported: read from disk; the port takes the list as an argument and defaults to `saas_feature, ui_component, ui_page`, which the parity test compares with Python's registry |

Python's lock-retry loop is not ported (the port waits on the SQLite busy timeout), the git HEAD
sha and the clock are arguments, and where Python would raise on a stored value of the wrong
type (a verdict that is JSON but not an object, a non-string commit sha) the port returns
`AuthorityError::Unsupported` and the parity test treats a refusal on both sides as agreement.
Other known differences: a JSON string holding a lone surrogate escape is refused; nesting beyond
900 levels is refused; the JSON error sentences are CPython 3.12's; the security-verdict regex
uses Unicode word boundaries where Python's `\b` differs around combining marks and some digits.
The doors that write these events live in `ds-doors` (see "Lifecycle doors"), `work-order close` among them.

### Artifacts

`set_wo_artifact`, the envelope `wrap`/`unwrap` (the exact `json.dumps(indent=2)` bytes), the
single-artifact, per-work-order and per-kind readers and the schema-tolerance rules (a database
without `instance_key`, or without the table, makes the writer return false) are ported. The
`ds-rs work-order artifact` commands expose them. The evidence tables other than
`business_work_order_artifacts` and the on-disk `.planning` copies are not ported.

## What `ds-checks` does not do yet

It executes checks; it does not decide where they run. Python resolves the project root from
the work order's project record (`core/work_orders/project_roots.py`: the declared path, git to tell a
repository from a worktree from a container, a bound checkout validated against the delivery
boundary); the port takes the root as an argument (`ds-rs work-order run-checks --project-root`,
default the current directory, as Python's `None`). Also not ported: the `validation.result_recorded`
telemetry event Python writes to the spool for each check; `.dream-studio/standards.yml` (a project
that declares one is refused a bare target, "could not run", instead of being run with pytest, and
`cmd:` targets are unaffected); the
LLM grader. The originating-symptom re-run, the gates that read `.planning` and provenance staleness live in `ds-doors` and `ds-authority`, not here. A bare pytest node id runs under
`--python` / `DS_PYTHON` where Python uses `sys.executable`. Differences in text: the wording of an
operating-system error follows Python's on Windows and on Unix and is checked as text only (a
missing command or directory is not in the parity run, because Python's own text differs by
platform); a SQLite float that Python prints as `1e+100` prints as `1e100`; `ran_in` prints the
root as given where Python's `Path` normalises separators; the child's standard input is closed where
Python's is inherited. A SQL-CHECK is not restricted beyond the read-only connection, as in Python:
`ATTACH` and `PRAGMA` run, and the former can create a file. `ds-rs work-order run-checks` writes
nothing and emits no event, and its exit code does not carry the verdict.

`main_ci` is called by `ds-rs work-order close` (the red-`main` refusal and the advisory warning). It reads
live only; the opt-in read-through cache (`_read_cache`, `_write_cache`, `clear_main_ci_cache`)
is `ds doctor`'s and `ds project state`'s and is not ported. The clock (`as_of`) is an argument.
Where Python lets an exception escape (a JSON number where `status` or `conclusion` should be
text, a non-text `headSha` handed to `git`, a non-text `title` in the warning), the port returns
`Raised` with Python's exception class, and `main_ci_blocks_close` reads it as Python's caller
does: unknown, which does not block. A document `json.loads` accepts and JSON cannot carry
(`NaN`, an integer beyond 64 bits in a field the status echoes) is `Raised` too. The text of an
`OSError` (`gh could not run: ...`) is the operating system's, so it differs from Python's; a
missing working directory is read as not-found, as Python does on POSIX (Windows words it
differently). The real runner runs with standard input closed where Python's is inherited.

## What `ds-queries` does not do yet

`work-order show --graph` (it needs the ready-set query), `project list --client` and `--by-client`, `project state`, `prd show`, `show` with `--project`/`--include-closed`, `work-order next`, `declared-reasons`, `milestone status` (reads `.planning` files from the working directory) and every other `ds` read: they decline and Python answers. The crate never writes and never creates a database. It does not reproduce Python's standard error (the unreleased-migration warning, tracebacks), only standard output and the exit code. Its migration list is the one the crate was built beside (`build.rs`), so a `ds-rs` and a Python tree from different revisions can disagree about whether a database is "behind"; install both from one build.

## What `ds-spool` does not do yet

After the canonical write it projects `execution.*` events into `execution_events` through
`ds_authority::execution`, on a connection of its own, and drops any failure, as Python does. It
does not do `assert_may_create_database` (the refusal to create an authority where an installed one was
lost). The text of a failure reason differs from Python's where the two parsers word it
differently (a JSON parse error, a non-UTF-8 file), and a JSON document using `NaN` or
`Infinity` is a parse error here. `session_harvester.py` and `lifecycle.py` are not ported.

## What `ds-projections` does not do yet

It does not take the legacy
`canonical_events` path (`apply_incremental`), and does not warn about event types missing from
the registry at registration. `projection_dead_letter.error_traceback` holds the error message,
where Python stores a traceback. The delay of a retry is rounded to a whole microsecond, ties to
even, as `timedelta` does; the parity test only exercises whole-second delays. The engine is
tested on the six built-in projections only, all of which read `business_canonical_events`; the
`ai` and `both` sources are ported from the Python text but no projection uses them.

## What `ds-analytics` does not do yet

It ports the schema, `events_fact` and `run_aggregation`. The Python token attribution module that once sat beside it was removed as dead code. The derivation reads SQLite with `rusqlite` and stages the
rows in DuckDB where Python attaches the file with the `sqlite` extension, so the port needs no
extension download. A difference that follows: a bare number stored in a `trace` or `payload`
column makes Python's derive raise `TypeMismatchException` (the column is declared text), and the
port stages the number as text and goes on. The crate links DuckDB v2.0.1 (`duckdb` crate
1.20001); the parity test runs whatever DuckDB `pip` installed, so the two engines have to agree on
every function the DDL uses, and the test is what says they do. One message differs by engine
version, which the aggregation test normalises: DuckDB 2.0 quotes a column called `day` in a
constraint error, 1.5 does not. `run_aggregation` takes the clock and the `source_db` label as
arguments where Python reads them from the environment.

## What `ds-native` does not do yet

Containment, the AST functions, the repo map, context packets and the egress proxy are written. The proxy does not decrypt TLS, so an HTTPS request shows as a tunnel (host, port, bytes), never its path or status; the Python harness starts it as a sidecar on an internal Docker network for a provider run started with `--egress-allow` (`core/verified_runs/egress.py`, `ds-rs egress --bind 0.0.0.0` inside the container); without that option the provider container still has its Docker bridge network. Call matching is by name only, not by type or import, so a packet over-reports callers where names collide; there is no Python reference to compare against, only the unit tests. Not written: the Ollama/stream-json telemetry parsers, copy-on-write isolation, and the C/C++ shims
(the Win32 Job Object and POSIX calls are made from Rust directly, which leaves nothing for a shim to
do). `ds-rs contain` (the JSON spec on standard input, the merged output in a file) is how Python reaches
`ds_native::contain`: `core/verified_runs/proc.py` `run_bounded` uses it when `DS_NATIVE_CONTAIN=1` and a `ds-rs` that
has the command is found (`DS_RS_BIN` or `PATH`), and runs the check itself, as before, when either is missing; the
default is off (`tests/install_checks/test_native_contain.py` runs every case through both and compares the
`BoundedRun`; it differs only in `duration_s`, a clock, and in how a contained POSIX check is ended if `ds-rs` itself
is killed: it is in a session of its own, so only the Rust side's own timeout reaches it). `KILL_ON_JOB_CLOSE` is the
Windows backstop for a parent that dies before it calls `TerminateJobObject`; no test kills the
parent, so that flag is not exercised. On Unix the group kill after a normal exit trusts that the
child's pid has not been reused as another process group in that instant. A function nested in
another is part of the outer one, and a file with a syntax error is refused whole (the repo map lists
it with the error), as Python's does. A file nested deeper than 1,500 levels is refused as Python's
parser refuses one that overflows its recursion limit.

## Cutover

`CUTOVER.md` surveys every `ds` command against the Rust surface, describes the routing mechanism (`interfaces/cli/ds_route.py`, `DS_RS_BIN`, `DS_FORCE_PYTHON`, `ds --which-impl`) and lists what blocks deleting each Python module. `ds spool ingest`, the thirteen `ds-queries` reads and the `ds work-order` commands under "Routed" in `CUTOVER.md` route today, and the work-order doors `start`, `task-start`, `task-done`, `create`, `add-task` and `close`.

## Next

`CUTOVER.md` owns the counts and this section quotes them: `ds` has <!-- cc:groups -->35<!-- /cc --> command groups and <!-- cc:leaves -->159<!-- /cc --> leaf
commands, and <!-- cc:routed -->80<!-- /cc --> of the <!-- cc:leaves -->159<!-- /cc --> leaf commands route to Rust today ("Counts" in `CUTOVER.md`), so <!-- cc:unrouted -->79<!-- /cc --> do not.
The figures are computed from the argparse tree and `interfaces/cli/ds_route.py` (`py -m core.gates.cutover_counts --write`),
and `tests/unit/test_rust_docs_agree.py` fails when they differ from the code, in either document.

What stands between the <!-- cc:unrouted -->79<!-- /cc --> and Rust, in the order `CUTOVER.md` ("Plan: the remaining groups") takes it:

1. **A per-route grammar in the router.** The router carries one flag (`--home`) and no positional, so
   a leaf with `--refresh`, `--eval-id`, `TARGET_PATH`, `RUN_ID` or `NAME` can be ported but not routed
   (`grader profiles --grader-profile`, `eval compare`, `eval list`, `verified-run marker`, the `mcp`
   token and client writers). The grammar goes in `ROUTED` and is checked against argparse's own
   accepted set.
2. **The authority-opening guards in `ds-store`.** `eval registry`, `eval queue` and `projection` with
   rows reach the authority through `DatabaseRuntime`, whose first use sets WAL and runs the
   migrations (released-version gate, pre-migration backup, lost-authority refusal). They route once
   `ds-store` carries those guards or can prove the authority already matches the code's schema.
3. **`mcp serve`, last in its group.** The server is `auth.py`, `server.py`, `app.py` and 17 tools in
   `tools.py`, and the tools call engines Rust has not ported (project, milestone, `doctor`, the
   board). The steps, each its own change: the auth writers, `handle_message` over a golden corpus,
   the tool manifest as data, the handlers in the order their libraries are ported, the transport,
   then the launchers' list.
4. **The verified-run record** (`list`, `show`, `approve`, `promote`): the evidence chain
   (`evidence.py`), the review view (`review.py`), the two read commands, then the owner actions.
5. **`ds self-install` without Python.** The activation step is ported (`ds-install::app`); the rest
   needs the migrations runner wired to `ds-install`, the authority-count reads and refusals built on
   them, and a decision on where release binaries come from.
6. **Deleting a Python module** needs its command routed and its parity test on golden fixtures. For
   `spool/ingestor.py` that still leaves the creation guard (`assert_may_create_database`) and the
   Python callers that import it directly.

Some commands stay on Python by design: `ds doctor` (its file checks are ported as a library, not
routed), `version`, `validate`, `migrate`, `prove`, and the live halves of `eval`, `grader probe` and
`verified-run start`, which need a model, a container or a clone. There are no PyO3 bindings
(`CUTOVER.md`: command routing replaces them).
