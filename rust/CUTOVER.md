# Cutting `ds` over to Rust

The end state is a `ds` that is Rust, with no Python behind it. A Python module can be deleted per
component only after (1) `ds` routes the command to the Rust implementation, and (2) that
component's parity test no longer runs live Python but compares against frozen golden fixtures.
This document is step (1): what routes, what does not, and the mechanism.

## Mechanism

`interfaces/cli/ds_route.py` (standard library only) is the one place the decision is made. Every way
into `ds` calls it before the Python command tree is imported: the console script
(`pyproject.toml` -> `interfaces.cli.ds_route:main`), `ds_entry.py`, `python interfaces/cli/ds.py`
and `python -m interfaces.cli.ds`.

The launcher scripts make the same decision one step earlier, without Python: the launchers
`ds self-install` writes (`<home>/bin/ds.cmd` and `ds`, the PATH `ds.ps1`, which the other PATH
launchers delegate to) and the checkout's `ds.cmd` and `ds.ps1` first run `ds-rs ds ARGS` and run
Python only when it exits 78 or 2, with the same arguments and the same untouched standard input
(a declining `ds-rs` reads none). Any other exit code is the answer. `DS_FORCE_PYTHON` (the same
true values) skips the attempt and `DS_RS_BIN` names another binary; the binary is `<home>/bin/ds-rs`
(`ds.exe` is a Python console script, so a launcher cannot look next to it). A routed command through
a launcher therefore pays the Rust process only, about 8 ms, and an unrouted one pays one extra short
process (`ds-rs` parses the line, finds it is not on its list, exits 78). The Python router below
stays for the entries that are not a launcher (`python -m interfaces.cli.ds`, the console script
run directly).

A command goes to Rust only when all of these hold:

1. its words (the arguments with `--home` removed) are exactly one entry of `ROUTED` in `ds_route.py`;
2. the line carries nothing but `--home` (argparse accepts abbreviations, `--flag=value` and any
   order; the router carries none of that, so every spelling it forwards is one Rust answers);
3. `DS_FORCE_PYTHON` is not `1`, `true`, `yes` or `on`;
4. a `ds-rs` binary is found: `DS_RS_BIN`, else `<home>/bin`, next to the launcher or console script,
   next to the interpreter (a venv's `Scripts`/`bin`), or in the source root. `PATH` is not searched,
   so a stray older `ds-rs` cannot answer for `ds`;
5. the binary takes it: `ds-rs ds ARGS` exits 78 before it has read standard input, written a file
   or printed a byte when only Python can answer, and exit 2 from a binary too old to know the `ds`
   subcommand. Both fall back to Python.

Otherwise Python runs exactly as before. `ds --which-impl COMMAND...` prints which implementation a
command resolves to and why, and runs nothing.

### Command prefixes with arguments (`ROUTED_ARGS`)

`ROUTED` entries take no arguments: the router forwards only `--home`. A command with options or
positionals is listed in `ROUTED_ARGS` instead, by its command prefix (`escalation resolve`). The
router forwards the whole line (a `--home` only in front of the command, where argparse takes global
options) and `ds-rs ds` parses the rest itself in crate `ds-cmds` (`args.rs`), taking exactly: `--name
value` and `--name=value` for a declared option in its full spelling, declared flags on their own,
and the declared number of positionals. Everything argparse would interpret is declined with exit 78
before standard input was read or anything was written or printed, so Python prints its own usage and
error: abbreviated options, `-h`, an option-looking value, `--`, a repeated option, an `int` with a
sign, space or underscore, a value outside `choices`, a missing required argument, an unknown option,
an extra positional. The launchers already give `ds-rs ds` every line, so they needed no change.
`ds-rs ds --prefix-routes` prints the prefix list and a test fails when it differs from `ROUTED_ARGS`.

`ds-rs ds ...` lives in `rust/ds-cli/src/compat.rs`. It is separate from the native `ds-rs` surface
(`ds-rs spool ingest --root --db` prints JSON, not what `ds spool ingest` prints) so the native
commands keep their contract. `ds-rs ds --routes` prints the list; a test fails when it differs
from `ROUTED`.

Adding a command is three things together: the Rust side in `compat.rs`, the entry in `ROUTED`, and
nothing else, because `tests/install_checks/test_ds_rust_routing.py` runs every entry of `ROUTED`
through both implementations on identical isolated homes and compares stdout byte for byte, the
exit code, the spool files and the canonical rows left behind.

### Where the decision is made, and what it costs

The decision is made in Python, as the first thing the entry does, so a routed command still pays
for one Python start-up. The launcher scripts cannot make it without Python only by being edited,
and #1032 owns them; the protocol is built so that edit is small (run `ds-rs ds %*`, and run Python
when it exits 78 or 2).

Measured on Windows 11, release build, `ds spool ingest` over an empty inbox, median of 15 runs:

| Route | ms |
|---|---|
| Python, `DS_FORCE_PYTHON=1` | 206 |
| `ds.py` routed to Rust (Python start-up, router, Rust) | 67 |
| `ds-rs ds ...` directly (what a launcher that routes itself would pay) | 8 |
| bare `python -c pass` | 20 |
| an unrouted command (`version`) with the router present vs forced Python | 192 vs 184 |

So the router costs an unrouted command single-digit milliseconds, and a routed one 59 ms over the
direct call, almost all of it the interpreter.

## Survey

Python side: `ds --help` is 35 command groups and 150 leaf commands (`interfaces/cli/ds.py`,
`interfaces/cli/commands/`). Rust side: `ds-rs` (`rust/ds-cli/src/main.rs`) has `db`, `events`,
`spool`, `projections`, `ast`, `repo-map`, `egress`, `context`. Only the first four overlap a
Python group at all, and none of them takes Python's flags or prints Python's output. The rest of
`ds-rs` (`ast`, `repo-map`, `egress`, `context`, `events`, `db schema-dump`) is a new surface with
no Python `ds` command to replace.

### Routable now

| Command | Python contract | What Rust does |
|---|---|---|
| `ds [--home H] spool ingest` | no other flags; locations from `--home` (else `DS_SPOOL_ROOT`, `DREAM_STUDIO_DB_PATH`, `DREAM_STUDIO_HOME`); stdout `no events to ingest` when nothing was processed or failed, else `ingested: processed=N failed=N skipped=N`; exit 0 | `ds-rs ds ...` prints the same two lines (with `\r\n` on Windows, as Python's text mode does), exit 0 |

Why this one is routable: the native `ds-rs spool ingest` already did the work and has a parity
test against `spool/ingestor.py` (`ds-spool/tests/parity.rs`); the only difference was the output
shape and how the locations are named, so the compat layer fixes that on the Rust side. Python was
not touched.

Where `ds-rs ds spool ingest` declines (exit 78, Python answers) because only Python's answer is right:

- no `--home` and no `DREAM_STUDIO_HOME`, or only one of `DS_SPOOL_ROOT` / `DREAM_STUDIO_DB_PATH`
  with no home to fill the other (an installed app defaults to the home recorded in its own venv,
  which Rust cannot read), or a home spelled with `~`;
- the authority is missing, empty or has no `_schema_version`: Python's
  `assert_may_create_database` decides whether it may be created (it refuses in an installed home
  that lost its authority) and the Rust port does not carry that guard (`rust/README.md`, "What
  `ds-spool` does not do yet");
- any flag other than `--home` (`--debug`, `--source-root`, `-h`, abbreviations).

Known, deliberate differences that are not contract: an unusable spool root makes Python raise
(traceback on stderr, exit 1) and Rust print nothing on stdout and exit 1; the text of a failure
reason written under `failed/reasons/` differs where the two JSON parsers word an error
(`rust/README.md`). Neither reaches stdout.

### Routable now: command prefixes with arguments (`ds-cmds`)

Parity: `ds-cmds/tests/cli_parity.rs` (scenarios compared with the recorded Python CLI, golden
fixtures) and `tests/install_checks/test_ds_rust_routing.py` (every case run through both
implementations on identical homes: stdout and stderr byte for byte, the exit code, and the tables,
spool and diagnostics left behind; success, refusal and decline cases for every command). Where a
line is declined, the test asserts exit 78, no output and no write.

| Command | Notes |
|---|---|
| `ds config show`, `ds config set KEY VALUE` | `<home>/state/studio.db` `ds_config`. `show` prints sorted JSON and, like Python, an empty list when the file, the table or the read is not there. `set` upserts with the same SQL; it declines when the file is missing or the write fails (Python raises and prints the error) |
| `ds diagnostics list [--source S] [--category C] [--limit N]`, `ds diagnostics clear [--source S]` | `DS_DIAGNOSTICS_DIR`, else `<home>/state/diagnostics`. `list` reads each `*.jsonl` in `sorted(Path)` order, keeps lines that parse to an object, sorts newest `ts` first (stable) and cuts to the limit; a bad line ends that file, as Python's `except` does. Declines a log whose `ts` is not text. `clear` truncates in directory order, as `glob` yields them |
| `ds escalation list [--all] [--json]`, `status WORK_ORDER_ID [--json]`, `resolve WORK_ORDER_ID [--type T] [--note N] [--json]` | the `escalation` artifacts of `business_work_order_artifacts`, through `ds-authority` `artifacts`. Text and JSON output as Python prints them, `resolve` writes the same rewritten document and exits 1 when nothing was found. Declines a stored field that is not text or null (Python would print it as it is) and a malformed document it cannot read as `json.loads` does (a lone surrogate) |
| `ds status` | `installed_runtime_model` printed sorted. Answers only when `DREAM_STUDIO_SOURCE_ROOT` names the source root (otherwise it is the directory the Python packages were installed into, which only Python can see) and both it and the home exist (`Path.resolve()` of a missing path is not reproduced) |
| `ds restore-check --backup-path P` | needs `--home` (Python raises without it); resolves both paths as `Path.resolve()` does for paths that need not exist |
| `ds backup [--backup-dir D] [--execute]` | the plan, and with `--execute` the backup: `studio.db` copied as `shutil.copy2` does (bytes, permission bits, access and modification times) and `backup-manifest.json` written as `Path.write_text` does (CRLF on Windows). The manifest's `schema_version` is the newest migration the Rust binary was built with (`ds-install/build.rs` reads `core/event_store/migrations`), where Python counts the migrations shipped beside the Python code that runs; `ds self-install` builds both from one commit, which keeps them equal. Declines before writing when the authority path exists and is not a file (Python raises after creating the directory) |
| `ds restore BACKUP_PATH [--execute] [--force] [--backup-dir D]` | the dry run, the refusal of a backup that is not restore-ready, and `--execute`: a pre-restore backup of the current state first (default `<home parent>/<home name>-restore-backups`), then `studio.db` and `files.db` replaced from the backup with their `-wal` and `-shm` sidecars removed first. Declines before writing a byte when a sidecar is a directory or the backup holds the very file it would restore over (Python raises part-way through) |
| `ds repair` | the plan document. Python runs the whole doctor and keeps one fact from it, whether `<home>/state/studio.db` exists, so that is all the port reads; it writes nothing. Declines when `DREAM_STUDIO_SOURCE_ROOT` is set (that doctor would audit another source root) |
| `ds update [--dry-run]` | compares `<source root>/VERSION` with the marker `<home>/state/installed-version` and answers `already_current`, `update_available` (`--dry-run`) or the missing-`VERSION` error with exit 1. Answers only when `DREAM_STUDIO_SOURCE_ROOT` names the source root. A real update that would stamp the marker is declined: Python stamps only when the code it runs from is a source checkout (`is_source_checkout()`, `pyproject.toml` beside the Python packages), which Rust cannot see. Files holding `U+001C..U+001F` (white space to Python's `str.isspace`, not to Rust's) or invalid UTF-8 are declined |

`backup` and `restore` live in crate `ds-install` (the file effects and the documents, parity-tested against golden fixtures recorded from `core/installed_productization_backup.py`, `ds-install/tests/parity.rs`); `ds-cmds` carries only the argparse contract and the printing. `tests/install_checks/test_ds_rust_routing_install.py` runs both implementations on the SAME directory (a snapshot put back between the two runs) so the absolute paths in the documents compare byte for byte; only the UTC second of a backup id is normalised, after checking it is a real timestamp within two minutes of now.

Every one of these declines (78) in a home with no authority schema where Python's lost-authority
guard applies (`status`, `escalation`), with no home at all (no `--home` and no `DREAM_STUDIO_HOME`,
or a home spelled with `~`), and for every spelling listed under "Command prefixes with arguments".
`escalation` and `config` also need `DREAM_STUDIO_DB_PATH` to be unset or to name `<home>/state/studio.db`
(Python's artifact store and guard would otherwise open two different files).

### Stay on Python, and why

Surveyed for this series and NOT ported, because the answer is not a function of the home:

| Command | Why |
|---|---|
| `ds version`, `ds validate`, `ds migrate status` | print or compare `latest_migration_version()` and the pending-migration list, both read from `core/event_store/migrations/` beside the Python code (`code_root()`), and `version`/`validate` print the Python source root. Rust has no way to see which migrations that Python ships |
| `ds migrate activate`, `ds migrate init` | run the migrations, take a backup, apply the released-version gate and the creation guard |
| `ds doctor` | runs a roster of installed-runtime checks, several of which audit the Python source tree itself (schema coherence over Python source, overhead, pack work-order types, `installed_app.code_root`, `is_source_checkout`) and ask `gh` about main; a byte-identical document needs that tree, which Rust cannot see. The checks that read only files are ported as a library (`ds-install` `doctor.rs`, below), ready for a Rust doctor that reports what it can see |

### Read-only queries (`ds-queries`)

| Command | Python | Contract carried |
|---|---|---|
| `ds work-order list [--project P] [--status S]` | `core/work_orders/queries.py` `list_work_orders` | one JSON document (`json.dumps(indent=2)`), priority then age, an empty filter value is no filter |
| `ds work-order tasks ID [--verbose\|-v]`, `ds task list ID [--verbose\|-v]` | `list_tasks` | the same document; `--verbose` adds `description` and, when the column exists and holds one, `acceptance_criteria` |
| `ds work-order show ID` | `get_work_order` | the whole work order: boundary, amendment history, tasks with `why`, dependencies both ways |

These read `studio.db` and print; the crate opens it read-only and the router test asserts the file is
byte-identical afterwards. What makes a read routable is not the SQL, which is copied text for text, but the
three things Python does around it, each of which `ds-rs ds` reproduces or declines before reading a row:

- **The command line.** `ds-queries/src/args.rs` accepts only `--home` first, the command words, then the
  operands and options in full (`--flag value` or `--flag=value`, none repeated, no operand or value that
  begins with `-`, no `--`). argparse accepts abbreviations, repeats and options ahead of operands, and exits 2
  for `--home` after the command (`ds work-order list --home H` is an error in Python); every one of those is a
  decline, never a reading. The router's own check (`QUERY_SHAPES` in `ds_route.py`) is the same grammar.
- **The open.** Python reads through `_connect`, which applies any pending released migration first and refuses a
  database newer than the code, so a read can write. `ds-queries/src/gate.rs` answers only where that open is a
  plain read: the schema is at the newest shipped migration, or behind only by migrations above
  `.released_version` (Python skips those with a stderr warning unless `DREAM_STUDIO_APPLY_UNRELEASED` is set;
  an activation recorded in `migrations-activated-version` beside the database counts as released). The
  shipped migration list and the sentinel are read at BUILD time (`build.rs`), so a `ds-rs` older or newer than
  the Python beside it can disagree; the self-install copies both from one build.
  A missing, empty or schema-less database is Python's (its creation and lost-authority guards).
- **The home.** `--home`, else `DREAM_STUDIO_HOME`; with neither (an installed app defaults to the home recorded
  in its own venv), a `~` home, or a `DREAM_STUDIO_DB_PATH` naming another file, the answer is Python's.

A value Python cannot print or slice (a BLOB, text that is not UTF-8, a number where a string is sliced), a
stored amendment that is valid JSON but not an object (Python raises `AttributeError`), and any SQL error are
declines too. `show` declines `--graph` and its other options. Not carried: Python's standard error
(the unreleased-migration `RuntimeWarning` on a live home) and its tracebacks, which are not contract.

Evidence: `ds-queries/tests/parity.rs` compares every answered line with a frozen Python recording (a seeded
authority with unicode, NULLs, a 18 KB description, ties in every ordering, an unreadable amendment) and
asserts the declined lines are declined; `tests/install_checks/test_ds_rust_query_routing.py` runs both
implementations on identical homes (stdout bytes, exit code, stderr, authority file untouched), the databases
Python would migrate, refuse or not have, and `ds.py` end to end.

### Ported as a library, not routed: the file-reading checks of `ds doctor`

`ds-install::doctor` answers, as the same JSON values `core/health/doctor_checks.py` returns:

| Python | Rust | Declines where Python and Rust would read the file differently |
|---|---|---|
| `_check_failed_events` | `failed_events` (`*.json` files by `Path.suffix`, not recursive) | |
| `_check_stale_dbs` | `stale_dbs` (`rglob("*.db")`, depth-first, links not followed) | a name that is not UTF-8; on Windows any link or junction (`DirEntry` and `std` classify them differently) |
| `_check_dispatcher_hooks` | `dispatcher_hooks_present` (every failure is `false`, as there) | JSON only Python reads: `NaN`/`Infinity`, a lone surrogate escape, nesting beyond serde's limit, `1e999`, integers of thousands of digits |
| `retire_studio_hooks` | `retire_studio_hooks` (rewrites `settings.json` as `json.dumps(indent=2) + "\n"`, CRLF on Windows, only when a group was removed) | every shape on which Python raises (it has written nothing by then), floats and integers beyond 64 bits (Python's repr), a command that is a list or object (`str()` of it is a `repr`) |
| `_check_version_current` with `_code_sha` | `version_current`, `code_sha` (the nearest `app.json` above the code) | a checkout, where the sha comes from `git rev-parse HEAD`; `VERSION` or `installed-version` with `U+001C..U+001F` or invalid UTF-8 |

Not ported, with the reason: `schema_coherence`, `pack_work_order_types` and `overhead` audit the
Python source tree and its pack manifests; `installed_app` and `main_ci` need `code_root()`,
`is_source_checkout()` and `gh`; `authority_data` and `bypass_audit` read the authority and print
text built by `core/config/sqlite_bootstrap.py`. `ds doctor` itself therefore stays on Python; a
Rust doctor can report these checks (and say which it did not run) once it is wanted as its own
command with its own document, rather than as a byte-identical stand-in.

### Differs: Rust has something, the contract does not match

| Python command | Rust command | Exact differences |
|---|---|---|
| `ds migrate init` | `ds-rs db migrate --db F --migrations D [--target N]` | Python: `--db-path`, guards (released-version gate, pre-migration backup, refusal to create over a lost authority), stdout `{ok, created, schema_version, next}`. Rust: runs the migrations only (`rust/README.md`, "What `ds-store` does not do yet"), prints `{schema_version}`. `migrate status` and `migrate activate` have no Rust side |
| `ds projection list` | `ds-rs projections list` | Python prints a fixed-width table of `projection_state` rows (name, source, tables, counts, last run, last event ids). Rust prints a JSON list of the static registry (name, consumed types, tables, max retries) and reads no database |
| `ds projection rebuild NAME` | `ds-rs projections rebuild --db F --projection NAME \| --all` | Python: positional name, prints a progress line and `Done.  events_processed=N  rows_written=N  duration_ms=X` (wall-clock, so never byte-equal), exit 1 with the available names for an unknown projection. Rust: flags, `--all`, a JSON list of results, no duration |
| `ds projection status NAME`, `ds projection dead-letter list/retry/resolve`, `ds projection daemon status/start/stop` | none (`projections run` is the engine cycle the daemon loops over; there is no dead-letter or daemon command) | not ported |
| `ds spool archive`, `consolidate-year`, `archives list`, `archives inspect` | none | `spool/lifecycle.py` is not ported |
| `ds analyze aggregate` | none on the command line (the library is ported: `ds-analytics::run_aggregation`, parity-tested in `ds-analytics/tests/aggregate.rs`) | the nearest candidate for the next route: `ds-cli` does not depend on `ds-analytics` (DuckDB, about 3.5 minutes of build), and the command must resolve the analytics path and state label from the environment as Python does, take the lost-authority refusal (`reads_authority`), print `json.dumps(indent=2, sort_keys=True)`, and take the clock |

### No Rust side

Every command in these groups has none; the Python modules are the only implementation.

| Group (leaf commands) | Notes |
|---|---|
| `version`, `doctor`, `validate` (3) | see "Stay on Python, and why"; `ds-rs db schema-version` is one number inside `validate` |
| `migrate status`, `migrate activate` (2) | see `migrate init` above and "Stay on Python, and why" |
| `files list/add/write/read` (4), `usage record` (1), `gate record` (1) | |
| `project` (15), `profile` (4), `client` (10), `milestone` (5), `design-brief` (6), `prd` (2), `task` (4) | `ds-authority` replays the events these doors write into `business_*` tables; the doors themselves (`register`, `create`, `close`, ...) are not ported |
| `work-order` (35) | the status vocabulary and transition table are ported, and `ds-rs work-order start`, `task-start`, `task-done`, `create`, `add-task` and `close` (crate `ds-doors`, parity-tested, not routed: see the appendix below); every other command (gates, review, verify, artifacts, packet, graph) is not. `close` is the full gate roster (`ds-authority` `close_exec`), the independent-review gate and its waivers (`close_review`), `wo_commits_after` (`ds-doors` `GitProbe`), the originating-symptom re-run (`ds-doors` `symptom`), the advisories (`close_advisories`) and the red-main read (`ds-checks` `main_ci`), sequenced as Python does and printing its documents. It refuses `--force`, `--owner-answer`, `--skip-verify`, `--accept-structure`, `--message`, a bound checkout, a pack type and a work order with no stored review verdict that needs one (the inline LLM review); nothing routes to it, because a close writes ids and timestamps that differ run to run |
| `pulse` (1), `grader profiles` (1), `prove` (1), `ci watch` (1), `analyze intake` (1) | |
| `eval` (9) | |
| `self-install` (1) | not portable as it is, because it builds a Python application; the survey and the Python-free replacement are in "Appendix: installing and updating without Python", and its activation step is ported (`ds-install::app`) |
| `mcp` (6), `verified-run` (8) | `ds-native` ports containment, AST and the repo map the harness will use, and nothing in the harness calls it yet (`rust/README.md`) |

Rust-only, no Python `ds` command: `ds-rs events write|submit|query`, `db schema-dump`, `ast`,
`repo-map`, `context`, `egress`. `core/verified_runs/native.py` already calls `ds-rs ast`.

Counts: 18 routable commands of 150 (`spool ingest`, the four queries above; `config` 2, `diagnostics` 2, `escalation` 3, `status`,
`restore-check`, `backup`, `restore`, `repair`, `update`). `spool` has the exact-route command (and four unported ones), `work-order` and `task`
have the reads above (and the rest not routed), `migrate`, `projection` and `analyze` have a differing or library-only Rust
counterpart for part of the group, `config`, `diagnostics`, `escalation` are routed whole, and the other groups have nothing.

## What blocks deleting a Python module

For `spool/ingestor.py` (the only routed component):

1. DONE. The launcher scripts run `ds-rs ds` before Python (see "Mechanism"), and `ds self-install`
   installs `ds-rs` into `<home>/bin` (`--ds-rs <binary>`, else `DS_RS_BIN`, else
   `rust/target/release/ds-rs`; `--build-ds-rs` runs `cargo build --release -p ds-cli` first; it
   refuses with the places it looked when there is none, and `--no-ds-rs` opts out). The binary must
   pass `ds-rs ds --routes` (a build older than the `ds` surface is refused, since every launcher
   would read its exit 2 as "run Python"). It is copied before `app/current` moves and before the
   launcher is written, staged beside the destination and swapped in whole; a running `ds-rs.exe`
   on Windows makes the install stop with nothing switched.
2. DONE for the spool, event and authority components. `ds-spool`, `ds-events` and `ds-authority`
   parity tests compare against frozen golden fixtures under each crate's `tests/golden/`, recorded
   once from the Python reference by `rust/tools/regen-golden.sh` (mechanism: the `ds-golden` crate;
   `rust/README.md`, "Golden fixtures"). A normal `cargo test` starts no Python; CI runs
   `DS_GOLDEN=check` to prove the fixtures still equal the live reference until the Python is
   deleted. Still live Python: the `ds-store`, `ds-projections` and `ds-analytics` parity tests.
3. The creation guard (`assert_may_create_database`) is Python's. Either Rust ports it (then the
   "no authority" decline goes away) or the ingest in a fresh home stays a Python path.
4. Other Python code imports `spool.ingestor` directly, not through `ds`; routing `ds spool ingest`
   does not retire it, and those callers must move to the Rust path first. The importers (a grep of
   `from spool.ingestor import` outside `tests/` and `rust/`):
   - `ingest` / `ingest_pending`: `core/projections/runner.py` (the projection tick flushes the spool
     first), `core/telemetry/session_gate.py`, `core/telemetry/session_usage.py`,
     `emitters/claude_code/run.py`, `interfaces/cli/ds_spool.py` (the `ds spool ingest` command the
     router answers), `scripts/spool_restore.py`;
   - `_write_to_dual_canonical`, a private writer: `core/event_store/event_store.py` (two call sites).
   `emitters/claude_code/emitter.py` only mentions the ingestor in comments, and
   `core/work_orders/backfill_creation_events.py` records that it stopped importing the private
   writer. The gate `rule4-ingestor-sole-event-writer` also names `spool/ingestor.py` by path, so
   deleting the file means changing that gate in the same change. Installs made with `--no-ds-rs`
   have no Rust binary, so the Python ingestor cannot go while they are supported.

Until then Python stays the reference for every component, and nothing is deleted.

## Appendix: lifecycle doors

`ds-rs work-order start`, `task-start`, `task-done`, `create`, `add-task` and `close` (crate `ds-doors`) validate, spool the same
canonical event Python does and apply the same rows, checked against Python after every step of
scripted scenarios (`ds-doors/tests/doors_parity.rs`, and `close_parity.rs` for `close`). They are native surface and are not in the
router's allowlist: the router test compares stdout byte for byte, and these doors print event
ids and timestamps, resolve `--home`, the source root and the installed packs, and refuse (rather
than port) the bound-checkout start and pack-declared work order types; `close` also refuses `--force`,
`--skip-verify`, `--owner-answer`, `--accept-structure`, `--message` and a work order whose review nobody has
run (Python would run the LLM graders inline). A run Python would route
to a bound checkout or a pack type must therefore stay on Python, and the router cannot tell which
before it has read the database. No Python module becomes deletable because of them.

## Appendix: executing close gates

`ds-rs work-order run-checks` (crate `ds-checks`) executes a work order's TEST-CHECK and SQL-CHECK
acceptance criteria and prints either the results or the verdict of `executable_ac` /
`all_tests_pass`. It is native surface, not a replacement for a `ds` command: Python's
`ds work-order verify` and `close` run these checks as part of flows that also resolve the project
root, call the grader and write events, none of which is ported, so nothing routes to it and no Python
module becomes deletable because of it. `rust/README.md` ("What `ds-checks` does not do yet") lists
the differences.

`ds_checks::main_ci` (`main_ci_status`, `main_ci_warning`, `main_ci_blocks_close`,
`project_repo_root`) is the red-`main` read a close refuses on, over a `Subprocess` trait so `gh`
and `git` can be scripted. `ds-rs work-order close` calls it, which routes nothing and makes no Python
module deletable. Its parity test replays a golden
fixture recorded from `core/health/main_ci.py` and `core/work_orders/close_main.py`.

## Appendix: the PyO3 bridge is superseded by command routing

Work order 25f95cb5 listed "PyO3 native extension bridge" beside `ds-cli` as a strangler-fig step: Rust
exposed to Python as an importable extension module. It is not built, and its task is moot, because the
direction this document describes replaces it.

- The end state is a `ds` that is Rust with no Python behind it. A PyO3 module makes Python the host
  and Rust the guest, which is the opposite arrangement, and every binding written for it is deleted
  work the day Python goes.
- What `ds` runs in Rust is decided per command by the router (see "Mechanism": `ROUTED`, `ds-rs ds`,
  the launchers' `ds-rs` first rule), and the contract of each routed command is compared byte for byte
  with Python's by `tests/install_checks/test_ds_rust_routing.py`. A library call from Python has no
  such contract to compare and would bypass the router.
- Where Python code still needs something Rust does, it already calls `ds-rs` as a child process, with a
  timeout and a size cap, and falls back to Python when the binary is absent (`core/verified_runs/native.py`
  for `ast` and `context`). That keeps the one-binary release and
  avoids a wheel per Python version and platform (maturin or setuptools-rust) for a boundary that is meant to
  disappear.
- The parity tests compare ports with Python through the crates' own APIs and frozen golden fixtures,
  not through an extension module, so nothing in the testing plan needs the bridge either.

If a Python-side caller ever needs a call that a child process makes too slow, that is a reason to route
the command it serves (or to move that caller to Rust), not to add a binding.

## Appendix: installing and updating without Python

`ds self-install` (`core/self_install.py`) is the one installed-runtime command that cannot be a
byte-identical port, because what it builds is a Python application. This is the survey of what it
does, which steps need Python, and the replacement that needs none.

### What `ds self-install` does today

| Step | Done by | Needs Python |
|---|---|---|
| Resolve the plan: `git rev-parse` the ref, read `VERSION` at that commit (`git show`), name the app `<version>-<sha10>` | `git` | no (the port would call `git` too) |
| Guards: the authority-creation guard, the replaced-authority and dropped-counts refusals, the live-app refusal | `sqlite_bootstrap`, `authority_data` | the logic is Python; the facts are SQLite reads (`doctor.rs` ports the file checks; the counts are the next piece) |
| Export the commit: `git archive <sha>` into a build directory | `git` | no |
| Build a wheel: `python -m pip wheel --no-deps` over the export | pip, setuptools | **yes** |
| Create the environment: `python -m venv H/app/<id>/venv` | the venv module | **yes** |
| Install: `venv/python -m pip install -r requirements.lock <wheel>` | pip, network or a wheel cache | **yes** |
| Write `app.json` last (an app directory without it is an interrupted build), and the app-home marker in the venv | Python | no (a JSON file) |
| Smoke test: run `venv/ds --help` | the new app | **yes** (it runs the Python app) |
| Back up the authority: `VACUUM INTO` a consistent copy, kept (newest 5) | `sqlite3` | no (SQLite) |
| Migrate: the NEW app's `-I -c` probe applies the migrations to the authority | the new app's Python | **yes**, but the migrations are SQL files |
| Install `ds-rs` to `H/bin/ds-rs` (staged, hashed, swapped in whole) | copy | no |
| Switch `H/app/current` (junction on Windows, symlink elsewhere, new link built first), write `H/app/previous`, write `state/installed-version` = `<version> <sha>`, write the launcher `H/bin/ds(.cmd)` | `os`, `_winapi` | no |
| Record the authority counts as the baseline, prune old backups, re-point stale PATH launchers | Python | no |
| `rollback`: the previous app id from `app/previous`, a schema probe by the previous app's Python, switch back | Python | the probe |

Every step that needs Python is one of three things: building the Python application (wheel, venv,
pip), running it to prove it starts, and running its migrations. The rest is file and SQLite work.

### The replacement

Once `ds` is Rust, the application IS the binary, so the three Python-only things disappear:

1. **The app is a directory holding the binary.** `H/app/<version>-<sha10>/ds-rs(.exe)` and
   `app.json` (written last, as now). No wheel, no venv, no pip, no network, no
   `requirements.lock`. The binary is the one built from `<sha>` by CI (a release artifact) or by
   `cargo build --release` in a checkout; `ds-rs install --binary PATH` copies it in, staged and
   hashed as `_install_ds_rs` does today.
2. **The smoke test runs the staged binary.** `ds-rs --version` and a read-only command
   (`ds-rs ds version`) against the new directory, before anything the running system reads is
   touched. Same order as today: everything that can fail runs before `current` moves.
3. **Migrations travel with the binary.** `ds-store`'s runner (`ds-rs db migrate`) reads the
   migration files from a directory it is given, and `ds-install` already reads the newest version
   at build time (`build.rs`, `LATEST_MIGRATION_VERSION`); embedding the files in the binary the
   same way (a build script that includes them) is the one new piece of build work, and removes the
   need for a source tree at install time. The "migrate by the NEW app" step becomes "migrate with
   the staged binary", after a `VACUUM INTO` backup made through `rusqlite` (the same SQL).
4. **The switch is unchanged** and needs no Python: build `current.new` as a junction or symlink,
   swap it in, write `previous`, write `installed-version`. `ds-install::app` ports this step
   (below). The launcher becomes a two-line script that runs `H/app/current/ds-rs ds "$@"` (the
   Python launcher already tries `ds-rs` first and falls back to the venv `ds`; the fallback is
   what goes away).
5. **Rollback** moves `current` back to the app named in `previous` after the staged
   schema check (the highest applied migration is not newer than the previous binary's embedded
   `LATEST_MIGRATION_VERSION`), with no probe through Python.
6. **Update** is `install --binary` of a newer build followed by the switch; `ds update` today only
   stamps the marker and that is the whole of what the Python version can do without a build.

What the port keeps: the refusals (a drop in the business counts, a replaced authority, the live app
that is not a link), because they protect data and are SQLite reads, ported with `doctor`'s counts.

What it removes: a Python interpreter on the machine, pip, network access for installing, and the
`-I -c` probes. The install is then a copy, a hash comparison, a SQLite backup, migrations and one
link swap, all of which can be tested in an isolated temporary home.

### What is implemented

`ds-install::app` ports the activation step: `switch_current` (a new link staged beside `current`,
swapped in, the old one put back if the swap fails), `previous` and `installed-version`, and
`read_current`. The link is a junction made with `mklink /J` on Windows (no privilege; it needs an
existing target, as `_winapi.CreateJunction` does) and a symlink elsewhere. `tests/app_parity.rs`
runs 9 scenarios through Python's `_activate` and through the port on the same tree and compares
the whole tree after every step (apps, links and where they point, `previous`, the marker's bytes;
a real or empty directory where `current` should be is refused by both and leaves the same
staged link behind); the launcher write is not part of it, because its content names the Python
environment this replacement removes. 12 hand mutants: 10 killed, 2 equivalent on Windows
(`fs::rename` already replaces a junction, so removing the old link first is a precaution Python
needs; and refusing a real directory is also what the failing rename does). Nothing routes to it
yet: there is no `self-install` command in Rust. The rest is a design: the
installer needs the Rust migrations runner wired to `ds-install`, the authority-counts reads
(`authority_data`) and the refusals built on them, and a decision on where release binaries come
from (a CI artifact per commit).
