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

### Read-only queries (`ds-queries`)

| Command | Python | Contract carried |
|---|---|---|
| `ds work-order list [--project P] [--status S]` | `core/work_orders/queries.py` `list_work_orders` | one JSON document (`json.dumps(indent=2)`), priority then age, an empty filter value is no filter |
| `ds work-order tasks ID [--verbose\|-v]`, `ds task list ID [--verbose\|-v]` | `list_tasks` | the same document; `--verbose` adds `description` and, when the column exists and holds one, `acceptance_criteria` |
| `ds work-order show ID` | `get_work_order` | the whole work order: boundary, amendment history, tasks with `why`, dependencies both ways |
| `ds project list [--status S] [--include-deleted]` | `core/projects/queries.py` `get_project_list` | `--status` defaults to `active`; `all` is every non-deleted status; `--include-deleted` lists every row, newest first |
| `ds project status ID` | `get_project_status` | the three counts (milestones, work orders, open work orders) or `Project not found: ID` (exit 1) |
| `ds project next ID` | `get_next_work_order` | the in-progress work order, else the first `created` one whose dependencies are all closed: milestone order (NULL last), sequence order (NULL last), age; the `ds work-order start ID` command is part of the document |
| `ds milestone list ID` | `core/milestones/queries.py` `list_milestones` | oldest first, the 8-character id beside the full one, the work-order count |
| `ds client list [--include-archived]`, `ds client show ID` | `core/clients/queries.py` | by name; `show` adds the client's non-deleted projects |
| `ds profile list`, `ds profile show` | `core/profiles/queries.py` | non-archived by recency; the newest active one, or `No active profile.` |
| `ds design-brief show ID` | `core/design_briefs/queries.py` | the newest brief as a document (`raw_output` never printed); with no brief, or a brief whose id is NULL, one plain text line, exit 0 |

The client and profile reads open the authority with a bare `sqlite3.connect` in Python (no migration, no
refusal of a newer database), so the router test checks them against a database behind a released migration too.
`project`, `milestone` and `design-brief` go through `_connect` and take the gate below.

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
declines too. `show` declines `--graph` and its other options; `project list` declines `--client` and `--by-client`
(another query and another error path), and `project state`, `milestone status` and `prd show` are not ported. Not carried: Python's standard error
(the unreleased-migration `RuntimeWarning` on a live home) and its tracebacks, which are not contract.

Evidence: `ds-queries/tests/parity.rs` and `parity_projects.rs` compare every answered line with a frozen Python recording (a seeded
authority with unicode, NULLs, a 18 KB description, ties in every ordering, an unreadable amendment) and
asserts the declined lines are declined; `tests/install_checks/test_ds_rust_query_routing.py` runs both
implementations on identical homes (stdout bytes, exit code, stderr, authority file untouched), the databases
Python would migrate, refuse or not have, and `ds.py` end to end.

Thirty more commands answer through `ds-rs ds` since the authority doors were ported (`ds --home H
project|client|milestone|profile|design-brief|task ...`): the list, what each declines and how the
router test compares them are in "Appendix: authority doors" below.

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
| `status`, `version`, `doctor`, `repair`, `update`, `validate` (6) | read the installed-runtime model, the doctor checks and the version marker; `ds-rs db schema-version` is one number inside `status` |
| `migrate status`, `migrate activate` (2) | see `migrate init` above |
| `backup`, `restore-check`, `restore` (3) | |
| `files list/add/write/read` (4) | |
| `escalation list/status/resolve` (3) | |
| `project` (7 of 15), `client` (3 of 10), `milestone` (1 of 5), `design-brief` (1 of 6), `prd` (2 of 2) | the number is the leaf commands with no Rust side; the other leaf commands of these groups are routed: see "Appendix: authority doors" for the 30 that are and why these 14 stay on Python |
| `work-order` (35) | `block`, `unblock`, `review`, `pushed`, `ci-failed`, `set-order`, `add-dep` and `remove-dep` are ROUTED (see "Routed: work-order status and ordering" below), and so are `delete`, `affirm-impact` and `artifact` ("Routed: delete, affirm-impact and artifact"). The status vocabulary and transition table are ported, and `ds-rs work-order start`, `task-start`, `task-done`, `create`, `add-task` and `close` (crate `ds-doors`, parity-tested, not routed: see the appendix below); every other command (gates, review, verify, artifacts, packet, graph) is not. `close` is the full gate roster (`ds-authority` `close_exec`), the independent-review gate and its waivers (`close_review`), `wo_commits_after` (`ds-doors` `GitProbe`), the originating-symptom re-run (`ds-doors` `symptom`), the advisories (`close_advisories`) and the red-main read (`ds-checks` `main_ci`), sequenced as Python does and printing its documents. It refuses `--force`, `--owner-answer`, `--skip-verify`, `--accept-structure`, `--message`, a bound checkout, a pack type and a work order with no stored review verdict that needs one (the inline LLM review); nothing routes to it, because a close writes ids and timestamps that differ run to run |
| `pulse` (1), `grader profiles` (1), `prove` (1), `ci watch` (1), `analyze intake` (1) | |
| `eval` (9), `config` (2), `diagnostics` (2), `self-install` (1) | |
| `mcp` (6), `verified-run` (8) | `ds-native` ports containment, AST and the repo map the harness will use, and nothing in the harness calls it yet (`rust/README.md`) |

Rust-only, no Python `ds` command: `ds-rs events write|submit|query`, `db schema-dump`, `ast`,
`repo-map`, `context`, `egress`. `core/verified_runs/native.py` already calls `ds-rs ast`.

Counts: 47 routable commands of 150 (`spool ingest`, the thirteen queries above, the eleven work-order commands below and the 22 authority doors of "Appendix: authority doors"). Of the 35 groups, `spool` has a routable command (and four
unported ones), `work-order`, `task`, `project`, `milestone`, `client`, `profile` and `design-brief` have the reads above (and the rest not routed), `migrate`, `projection` and `analyze` have a differing or library-only Rust
counterpart for part of the group, and the other 24 have nothing.

## Routed: work-order status and ordering

`ds [--home H] work-order block|unblock|review|pushed|ci-failed|set-order|add-dep|remove-dep ...`
(`rust/ds-cli/src/compat_wo.rs`, doors in `ds-doors`: `status.rs`, `ordering.rs`). Each prints one
document with no id or timestamp in it, so `tests/install_checks/test_ds_rust_wo_routing.py` can run
both implementations on identical homes and compare stdout, stderr and the exit code byte for byte,
and the rows and spool events they leave behind (ids and times normalised, since two runs of Python
differ in them too). Success and refusal paths of every command are in that list.

The contract is argparse's, taken strictly. One parser serves every routed command (`ds-queries/src/args.rs`;
`ds-cli/src/wo_args.rs` adds required options, `choices=` and `type=int` operands on top of it), and the
router's `_query_words` in `ds_route.py` reads one table per kind (`QUERY_SHAPES`, `COMMAND_SHAPES`): `--home` only before the command; every option in full (`--reason`, `--note`),
`--flag value` or `--flag=value`, none repeated; no operand or value that begins with a dash, no
`--`; exactly the operands the command has; `block` needs `--reason`; `set-order`'s number is ASCII
digits within a signed 64-bit integer. Anything else (an abbreviation, `-5`, `+5`, `5.0`, a missing
`--reason`, `-h`, a second `--home`, any other global option) exits 78 before the authority is
opened and Python answers, including Python's own usage error (exit 2).

`ds-rs ds` also declines (78, nothing read past a read-only look, nothing written) when:

- there is no home to resolve (`--home` or `DREAM_STUDIO_HOME`), the home is spelled with `~`, or
  `DREAM_STUDIO_DB_PATH` names another file than `<home>/state/studio.db`;
- the authority is missing, empty, not a database, has no `_schema_version`, or is not AT the newest
  migration this binary was built with (`ds_queries::gate::open_with(.., Stderr::Exact)`, the gate the
  reads use too, which differs only in answering a database that is behind by unreleased migrations only,
  where Python warns on standard error: the reads compare standard output and the exit code there, the
  writes compare standard error as well, so they decline). Python's `_connect` runs `run_migrations` first: a pending
  released migration is applied (the file changes), an unreleased one is skipped with a
  `RuntimeWarning` on standard error that names Python's own source file and line (so Rust cannot
  print it identically; a database in that state makes every Python command warn), and a database
  newer than the code raises. Only an authority at the newest shipped migration is answered, and
  that is checked by `test_a_database_python_would_migrate_or_warn_about_is_left_to_python`, whose
  oracle is Python itself;
- a door fails (`Err`): Python raises there too, and has written nothing the door had not.

What is the same as Python and proved by the golden parity scenarios: the refusal sentences, the
row writes (`blocked_from_status` when migration 158 is there, `priority = 'blocker'` on
`ci-failed`), the events (type, severity, payload key order, trace) left in the spool, no projection
tick, and an unwritable spool: `review`/`pushed`/`ci-failed` report `event_write_error` in the
document, `block`/`unblock`/`set-order`/`add-dep`/`remove-dep` swallow it, the row already written.

One parser and one gate: the work-order commands used to carry their own copies of both. Hand mutants of
every declining rule in the shared code (repeated `--home` or option, `=value` on a switch, an extra or
missing operand, an abbreviation, a dashed value, wrong command words, a missing required option, `choices=`,
the integer spellings, the migration-effect rule, the opt-in, an empty or `~` home, `DS_SPOOL_ROOT`, and the
write path using the tolerant gate or none): 21 run, 20 killed, 1 equivalent (non-ASCII digits are also
rejected by the `i64` parse behind them).

Routed commands in total: 47 of 150 (`spool ingest`, the 13 `ds-queries` reads, these 8, the 3 of the next section and the 22 authority doors).

## Routed: delete, affirm-impact and artifact

`ds work-order delete ID --reason R`, `affirm-impact ID [--auth] [--contract] [--migration] [--changelog] [--note N]`
and `artifact ID KIND [--instance KEY]`, under the same argument contract, home rules and decline rules as the
section above (`tests/install_checks/test_ds_rust_wo_routing.py`, 105 cases in all).

- `delete` (`ds-doors/src/delete.rs`, parity `operator_parity.rs`): the tasks and the work order get status
  `deleted` and the operator's words an `operator_decision` artifact in one transaction; the events follow
  (`task.deleted` for each task not already deleted, then `work_order.deleted`). A failed spool write is the
  document's `event_write_error` (`ok` false, rows kept); a failed artifact write its `artifact_error`. Same
  migration gate as the status commands.
- `affirm-impact` (`ds-doors/src/impact.rs`): Python opens the authority with `connect_existing` (no migration, no
  WAL or foreign-key pragma, a two-second wait), so only the schema check applies, not the migration level. A work
  order that does not exist is not checked for, as in Python. The document echoes the raw note; the artifact holds it
  stripped.
- `artifact`: prints the stored text (a provenance envelope is unwrapped) and a newline, through the platform's
  newline translation. The two answers Python gives on standard error (an unknown kind, no such artifact) are not
  carried: they exit 78 and Python prints them. Content that is not UTF-8 text declines.

Hand mutants of the two doors and of the three routes: 29 run, 28 killed, 1 equivalent (the kind check in `artifact`:
an unknown kind is never stored, so the lookup declines anyway).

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

## Appendix: authority doors

`ds --home H <group> <command> ...` for 30 leaf commands of `project`, `client`, `milestone`,
`profile`, `design-brief` and `task` is answered by the crate `ds-doors` (22 of them routed by `ds-rs ds`;
the 8 read verbs `client list|show`, `profile list|show`, `project list|status`, `milestone list`
and `design-brief show` are routed by `ds-queries` instead, see "Read-only queries", and no verb is
on two routes; `cli::READS_ROUTED_ELSEWHERE` lists them, and the parity scenarios still check the
crate's own answers to them, including `project list --client` and `--by-client`, which the query
shape does not carry and which therefore go to Python), modules
`clients`, `profiles`, `projects`, `milestones`, `briefs`, `active_task`; command grammar and
output in `cli`). Each is a pure authority door: validate, spool the same canonical event, run the
projection tick Python runs (or not, as Python does), print the same document. Parity is checked
after every step of scripted scenarios, against fixtures recorded from Python
(`ds-doors/tests/authority_parity.rs`, `golden/authority_*.json`; the reference script is
`tools/door_reference.py`, door `ds`, which runs `interfaces.cli.ds.main`).

| Group | Answered by the crate (the 22 routed ones; read verbs in italics are routed by `ds-queries`) | Left on Python, and why |
|---|---|---|
| `client` | `create`, *`list`*, *`show`*, `archive`, `delete`, `attach`, `detach` | `fit-check` (reads each project's open work and scores it), `cost` (reads the DuckDB analytics store), `backfill-events` (walks historical AI events and a git-derived attribution) |
| `profile` | `create`, *`list`*, `switch`, *`show`* | none |
| `project` | `register`, `onboard`, *`list`*, *`status`*, `set-active`, `deactivate`, `delete` | `start`, `state`, `fit-check` (`project next` is a read, routed by `ds-queries`; work-order selection and scoring, and `start` starts a work order from a checkout), `discover`, `bulk-onboard` (walk the file system), `readiness`, `standards` (read audit findings and the installed standards packs) |
| `milestone` | `create`, *`list`*, `delete`, `close --message M` | `status` (open gate checks), `close` without `--message` (runs the gate sequence and reads the `.planning` artifacts) |
| `design-brief` | *`show`*, `create`, `lock`, `update`, `set-system` | `reviewed-no-change` (the type registry and the installed packs) |
| `task` | `set-active`, `active`, `clear-active` (`task list` is a read, answered by `ds-queries`, above) | none |
| `prd` | none | `rescore`, `show` (the living document is a docstore file and the score reads the capability map) |

How the router decides. `ds_route.py` routes a door only when the line begins with `--home DIR` (the
only way the authority is named without the environment) and the command is in `DOOR_COMMANDS`
(and not in `QUERY_SHAPES` or `COMMAND_SHAPES`: a test checks the three are disjoint);
`ds-rs ds --routes` prints the same set and a test compares them. Rust then parses the line with
the grammar of Python's argparse restricted to exact spellings: no abbreviated flag, no `--flag=value`,
no repeated flag, no value that starts with `-`, no flag the command does not have. Anything else
is declined (exit 78) before anything is read or written, so Python's usage error, its
abbreviation handling and its help are Python's.

Declined before writing, for every door:

- the home is missing, is not a directory, or its authority has no schema;
- the authority is not at the schema the doors were ported against (`cli::HEAD_SCHEMA`, 163): Python's
  connection applies pending migrations as it opens (those at or below the released version; later
  ones only after `ds migrate activate`) and the port does not, so the doors answer an authority
  that is at that schema and Python answers every other. A test fails when a migration is added without
  that number moving. A home at the released schema (158 today) is therefore Python's until the
  operator activates the later migrations (`ds migrate activate --confirm`);
- `DS_ACTIVE_TASK_PATH` is set (the legacy JSON pointer), or `ds_config` is missing, or the legacy
  `active_task.json` exists: the task pointer lives in `ds_config` only on the Rust side;
- `project register` / `onboard` into a directory whose `.dream-studio-project` marker names another
  project (Python reads and rewrites the marker), and `milestone delete` of a milestone that still has
  non-deleted work orders (Python cascades through the work-order door);
- a column value Rust cannot render the way Python does (REAL or BLOB), in the read-only listings.

Differences that remain, none reaching stdout or the tables: a failure that makes Python raise
prints a traceback on stderr and exits 1, and Rust prints the error text and exits 1; the DuckDB
`events_fact` mirror is not refreshed after a projection tick (as for the lifecycle doors); a
`.dream-studio-project` marker is written with the platform's text-mode newline, as Python does, and
that is exercised on Windows only.

Router test (`tests/install_checks/test_ds_rust_routing.py`, "authority doors"). Each scenario runs
twice from an identical, freshly migrated and activated home at identical paths, once through
Python and once through `ds-rs ds`, and compares, after every command, stdout, stderr, exit code,
every table a door writes, the spool and the marker files: success, refusal and decline steps. The
two runs mint different ids and timestamps, so the test normalizes exactly two things
(`normalize()`): UUIDs, and ISO-8601 instants; the eight-character prefix of an id is erased only
when the full id is in the same text. The normalizer's own tests show it leaves names, statuses,
counts, dates and bare short ids alone, and two mutation tests show the comparison still tells two
different answers, and two different leftovers, apart.

## Appendix: usage and gate records

`ds-rs usage record` and `ds-rs gate record` (crate `ds-doors`, `usage.rs` and `gate.rs`) answer `ds usage record` and `ds gate record`: the same validation sentences and exit codes (0, 2 for a rejected report), the same event in the spool and the same rows after ingest (`ds-doors/tests/telemetry_parity.rs`, golden fixtures recorded from `cmd_usage_record` / `cmd_gate_record`). They are not in the router's allowlist: the router carries no flag but `--home`, and both commands are all flags. Adding them means teaching the router to carry a flag set for a command, which is a change to its contract (every accepted spelling, abbreviation and `--flag=value` form must answer identically). The port declines, writing nothing, a report token that is not a plain file name, a count above `i64::MAX`, a decision text Python would fail on with a traceback, and an authority that does not exist; a launcher that routed them would fall back to Python on exit 78 as for `spool ingest`. No Python module becomes deletable because of them: `core/telemetry/session_usage.py` and `session_gate.py` are still imported by `ds_usage.py` and `ds_gate.py`.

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
