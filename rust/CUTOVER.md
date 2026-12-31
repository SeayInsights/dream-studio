# Cutting `ds` over to Rust

The end state is a `ds` that is Rust, with no Python behind it. A Python module can be deleted per
component only after (1) `ds` routes the command to the Rust implementation, and (2) that
component's parity test no longer runs live Python but compares against frozen golden fixtures.
This document is step (1): what routes, what does not, and the mechanism.

## Mechanism

`interfaces/cli/ds_route.py` (standard library only) is the one place the decision is made. Every way
into `ds` calls it before the Python command tree is imported: the console script
(`pyproject.toml` -> `interfaces.cli.ds_route:main`), `python interfaces/cli/ds.py`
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


A second list, `ROUTED_WITH_ARGUMENTS`, holds commands whose arguments Rust reads itself
(`work-order start ID --in-sequence`): the router checks the two words, that no pack catalog is
importable, and hands over its own code root (see "Appendix: lifecycle doors"). `ds-rs ds
--verb-routes` prints that list and a test compares it too.

`ds-rs ds ...` lives in `rust/ds-cli/src/compat.rs` (and `compat_work_order.rs`). It is separate from the native `ds-rs` surface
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

Python side: `ds --help` is <!-- cc:groups -->35<!-- /cc --> command groups and <!-- cc:leaves -->159<!-- /cc --> leaf commands (`interfaces/cli/ds.py`,
`interfaces/cli/commands/`). Rust side: `ds-rs` (`rust/ds-cli/src/main.rs`) has `db`, `events`,
`spool`, `projections`, `ast`, `repo-map`, `egress`, `context`. Only the first four overlap a
Python group at all, and none of them takes Python's flags or prints Python's output. The rest of
`ds-rs` (`ast`, `repo-map`, `egress`, `context`, `events`, `db schema-dump`) is a new surface with
no Python `ds` command to replace.

### Routable now

| Command | Python contract | What Rust does |
|---|---|---|
| `ds [--home H] spool ingest` | no other flags; locations from `--home` (else `DS_SPOOL_ROOT`, `DREAM_STUDIO_DB_PATH`, `DREAM_STUDIO_HOME`); stdout `no events to ingest` when nothing was processed or failed, else `ingested: processed=N failed=N skipped=N`; exit 0 | `ds-rs ds ...` prints the same two lines (with `\r\n` on Windows, as Python's text mode does), exit 0 |

| `ds [--home H] projection list` | no other flags; the authority from `--home`, else `DREAM_STUDIO_DB_PATH`, else `DREAM_STUDIO_HOME`; stdout `No projections registered.` when `projection_state` is empty, exit 0 | the same line, exit 0, through a read-only connection |
| `ds [--home H] projection status NAME` | as above; a name with no `projection_state` row: nothing on stdout, `Projection 'NAME' not found in projection_state.` on stderr, exit 1 | the same sentence on stderr, exit 1 |

(A `<name>` word in a route stands for any one word: `ROUTED` in `ds_route.py` and `ROUTES` in
`compat.rs` spell it the same way, and the route-list test compares them.)

Why `projection list` and `status` answer only those two paths: as soon as Python has a row to show it
builds the projection engine (`_get_engine`), and that is not a read. `DatabaseRuntime` sets WAL mode
and runs the pending migrations, and registering the six projections inserts their `projection_state`
rows, so `ds projection list` leaves a different authority behind than it found. Rust cannot know
whether the migrations Python would run are pending, so it does not claim those. It declines (exit 78,
before opening anything for writing) when there is a row to show, when `status` names a row that
exists, when there is no database file, no table, or a name Python might not print, and Python answers.
`tests/install_checks/test_ds_rust_routing.py` runs each answered case through both implementations
(stdout, stderr and exit code equal, the database file byte for byte unchanged on both sides) and each
declined case (Rust exits 78, prints nothing, touches nothing; through the launcher Python answers).

`ds [--home H] work-order start | task-start | task-done | create | add-task | close ...` also route, with
their own rules; see "Appendix: lifecycle doors".

Why `spool ingest` is routable: the native `ds-rs spool ingest` already did the work and has a parity
test against `spool/ingestor.py` (`ds-spool/tests/parity.rs`); the only difference was the output
shape and how the locations are named, so the compat layer fixes that on the Rust side. Python was
not touched.

Six more commands are routable, all of them local reads that need neither a flag nor a positional
(the router carries only `--home`). They live in `rust/ds-cli/src/compat/`, share the Python-text
helpers in `pyout.rs` (`json.dumps(indent=2, sort_keys=True)` over `ds-authority`'s `PyJson`, the
platform newline, and the home and authority resolution `--home` implies) and are compared with the
live Python by `tests/install_checks/test_ds_rust_routing_local_reads.py` (over 100 home states, the
bytes, the exit code and everything left in the home) and with frozen Python answers by
`ds-cli/tests/local_reads_parity.rs` (reference `ds-cli/tools/ds_reference.py`).

| Command | What it prints | Where `ds-rs ds` declines (exit 78, nothing printed or written; Python answers) |
|---|---|---|
| `ds pulse` | the cached report from `<home>/meta/pulse-latest.json`, or `No pulse recorded yet. ...`; creates `<home>/meta` as Python does | no home, no authority schema; a pulse file that is not UTF-8, not an object, or has a `schema_version` newer than 1 or not an integer (a `SchemaVersionError` traceback); an `attempted_at` or `timestamp` outside `YYYY-MM-DDTHH:MM:SS[.f][Z\|+HH:MM]` (they decide "unfinished", and `datetime.fromisoformat` takes more spellings); non-ASCII text to print (Python encodes stdout with the locale codec). `--refresh` is never routed: it runs git and `gh` |
| `ds grader profiles` | which provider grades each of the five roles, from `DS_GRADER_PROFILE_<ROLE>`, the config file named by `DS_GRADER_PROFILE_CONFIG`, then the built-in `claude-cli` | `DS_GRADER_STUB` (names Python's own `sys.executable`); an env value `shlex.split` rejects; a config that is not UTF-8, or whose entry is not an object |
| `ds eval baseline` | every row of `ds_eval_baselines` in eval and version order (REAL values with Python's `float.__repr__`), `[]` for every error Python's `except` swallows | no authority file (Python creates an empty one); a BLOB value (`json.dumps` raises) |
| `ds mcp token` | the stored root token, `"created": false` | no stored token (Python generates one with `secrets`, writes the file and prints it); a token file that is not UTF-8 |
| `ds mcp client list` | the clients in `<home>/state/mcp-token.json` without their hashes | a file that is not UTF-8; `clients` or a client record that is not an object |
| `ds verified-run capabilities` | the static interface description; the three fields that depend on the host (`default_provider_isolation`, `default_check_isolation`, `provider_capabilities.claude`) are `wsl` on Windows and `docker` elsewhere, as `os.name` decides in Python | never |

None of these touches the authority except `eval baseline`, which reads it. `eval baseline` answers
only when the file exists; the others need no database. `ds pulse` also needs an authority with a
schema, the guard Python applies before it prints anything.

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
| `ds files list [--project-id P] [--category C] [--work-order W]`, `read NAME [--project-id P] [--version N]`, `write NAME --content TEXT [--allow-empty] [--category C] [--project-id P] [--content-type T] [--work-order W]`, `add PATH [--name N] [--category C] [--project-id P] [--content-type T] [--work-order W]` | the versioned docstore `<home>/state/files.db`, created on first use as Python's `ensure_files_schema` does (WAL, the same tables and indexes; a table that predates the category list or the `work_order_id` column is Python's to rebuild, so it is declined before it is touched). Table, JSON and KeyError-repr output as Python prints them; `write` reads the stored row back and compares checksum and bytes as Python does. Declines `write` without `--content` (it reads standard input in the platform's text encoding), a name with an extension and no `--content-type` (`mimetypes` reads the machine's registry or `mime.types`), and a stored value that is not UTF-8 on `read`. A files home needs no authority, so these answer in a home with no `studio.db` |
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

### Ported as a library, not routed: the file-reading checks of `ds doctor`

`ds-install::doctor` answers, as the same JSON values `core/health/doctor_checks.py` returns:

| Python | Rust | Declines where Python and Rust would read the file differently |
|---|---|---|
| `_check_failed_events` | `failed_events` (`*.json` files by `Path.suffix`, not recursive) | |
| `_check_stale_dbs` | `stale_dbs` (`rglob("*.db")`, depth-first, links not followed) | a name that is not UTF-8; on Windows any link or junction (`DirEntry` and `std` classify them differently) |
| `_check_dispatcher_hooks` | `dispatcher_hooks_present` (every failure is `false`, as there; a command is Studio's by the exact shape `studio_hook.rs` reads from `core/health/studio_hook_targets.json`) | JSON only Python reads: `NaN`/`Infinity`, a lone surrogate escape, nesting beyond serde's limit, `1e999`, integers of thousands of digits |
| `retire_studio_hooks` | `retire_studio_hooks` (rewrites `settings.json` as `json.dumps(indent=2) + "\n"`, CRLF on Windows, only when a group was removed) | every shape on which Python raises (it has written nothing by then), floats and integers beyond 64 bits (Python's repr); a group mixing Studio's hooks with others keeps the others, a command mixing Studio's with a user's (`&&`, `;`, `||`, `\|`, `>`) is kept whole, a `dream_studio_managed` group that holds hooks keeps the hooks that are not Studio's, a script named `hooks/run.py` that exists and cannot be read keeps its hook, a command whose quoting the shell may read differently is kept |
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
| `ds projection list` with rows in `projection_state` | `ds-rs projections list` | Routed only for an empty table (above). With rows Python prints a fixed-width table of them (name, source, tables, counts, last run, last event ids) and, before that is over, builds the engine, which changes the authority (WAL mode, migrations, six `projection_state` rows). Rust prints a JSON list of the static registry and reads no database. Declined |
| `ds projection rebuild NAME` | `ds-rs projections rebuild --db F --projection NAME \| --all` | Never byte-equal: Python prints `Rebuilding projection 'NAME' from canonical events ...`, builds the engine (the side effects above, even for an unknown name), and on success `Done.  events_processed=N  rows_written=N  duration_ms=X` with a wall-clock duration. Rust: flags, `--all`, a JSON list of results, no duration. Not routed, and `ds-rs ds` exits 78 for it |
| `ds projection status NAME` for a projection that has a row | none | Python prints the row, the dead-letter and retry counts and the row count of each target table, after building the engine. Declined; the unknown-name refusal is routed (above) |
| `ds projection dead-letter list/retry/resolve`, `ds projection daemon status/start/stop` | none (`projections run` is the engine cycle the daemon loops over; there is no dead-letter or daemon command) | not ported |
| `ds spool archive`, `consolidate-year`, `archives list`, `archives inspect` | none | `spool/lifecycle.py` is not ported |
| `ds analyze aggregate` | none on the command line (the library is ported: `ds-analytics::run_aggregation`, parity-tested against golden fixtures in `ds-analytics/tests/aggregate.rs`) | Not routable byte for byte, whatever the dependency costs: the success document ends in `"timestamp": <datetime.now(UTC).isoformat()>`, a wall-clock reading, and the rows it writes carry the same stamp. The only document without a clock is the `Could not connect to studio.db` error, which a command that has passed the `reads_authority` lost-authority check cannot normally reach. So `ds-cli` does not depend on `ds-analytics` (see "What the DuckDB dependency would cost"), and `ds-rs ds analyze aggregate` exits 78 |

### No Rust side

Every command in these groups has none; the Python modules are the only implementation.

| Group (leaf commands) | Notes |
|---|---|
| `version`, `doctor`, `validate` (3) | see "Stay on Python, and why"; `ds-rs db schema-version` is one number inside `validate` |
| `migrate status`, `migrate activate` (2) | see `migrate init` above and "Stay on Python, and why" |
| `project` (7 of 15), `client` (3 of 10), `milestone` (1 of 5), `design-brief` (1 of 6), `prd` (2 of 2) | the number is the leaf commands with no Rust side; the other leaf commands of these groups are routed: see "Appendix: authority doors" for the 30 that are and why these 14 stay on Python |
| `work-order` (35) | `block`, `unblock`, `review`, `pushed`, `ci-failed`, `set-order`, `add-dep` and `remove-dep` are ROUTED (see "Routed: work-order status and ordering" below), and so are `delete`, `affirm-impact` and `artifact` ("Routed: delete, affirm-impact and artifact"), `amend-boundary` ("Routed: amend-boundary") and `carry-over` ("Routed: carry-over"). The status vocabulary and transition table are ported, and `start`, `task-start`, `task-done`, `create`, `add-task` and `close` (crate `ds-doors`) are routed (see the appendix below); every other command (gates, review, verify, artifacts, graph) is not. `close` is the full gate roster (`ds-authority` `close_exec`), the independent-review gate and its waivers (`close_review`), `wo_commits_after` (`ds-doors` `GitProbe`), the originating-symptom re-run (`ds-doors` `symptom`), the advisories (`close_advisories`) and the red-main read (`ds-checks` `main_ci`), sequenced as Python does and printing its documents. It refuses `--force`, `--owner-answer`, `--skip-verify`, `--accept-structure`, `--message`, a bound checkout, a pack type and a work order with no stored review verdict that needs one (the inline LLM review) |
| `pulse --refresh`, `grader probe`, `prove` (1), `ci watch` (1), `analyze intake` (1) | `pulse` (cached read) and `grader profiles` are routed; see "Plan: the remaining groups" below for why each of these is not |
| `eval` (9; `baseline` is routed) | `eval` is classified in the plan below |
| `self-install` (1) | not portable as it is, because it builds a Python application; the survey and the Python-free replacement are in "Appendix: installing and updating without Python", and its activation step is ported (`ds-install::app`) |
| `mcp` (6; `token` and `client list` are routed), `verified-run` (8; `capabilities` is routed) | `ds-native` ports containment, AST and the repo map the harness will use, and nothing in the harness calls it yet (`rust/README.md`). The rest is classified in the plan below |

Rust-only, no Python `ds` command: `ds-rs events write|submit|query`, `db schema-dump`, `ast`,
`repo-map`, `context`, `egress`. `core/verified_runs/native.py` already calls `ds-rs ast`.

Counts: <!-- cc:routed -->80<!-- /cc --> routable commands of <!-- cc:leaves -->159<!-- /cc --> (`spool ingest`, the thirteen queries above, the eight work-order commands, the six local reads, the 22 authority doors of "Appendix: authority doors", six `work-order` doors, the three of "Routed: delete, affirm-impact and artifact", `amend-boundary`, `carry-over`, `projection list` and `projection status NAME` on the paths above, and `config` 2, `diagnostics` 2, `escalation` 3, `status`,
`restore-check`, `backup`, `restore`, `files` 4, `repair`, `update`). The table below is generated, not typed (`py -m core.gates.cutover_counts --write` rewrites it and every
figure wrapped in a `cc:KEY` comment marker in this file and in `README.md`; `tests/unit/test_rust_docs_agree.py` fails when
they differ from the code). A leaf command is a `ds` parser with no subcommands; an alias is one leaf; a
`<name>` in a route is an operand, not a command; a leaf is routed when an entry of `ROUTED`,
`ROUTED_WITH_ARGUMENTS` or `ROUTED_ARGS` is its words or a leading part of them. `migrate` and `analyze`
have a differing or library-only Rust counterpart for part of the group and route nothing.

<!-- cc-table:begin (generated by py -m core.gates.cutover_counts --write; do not edit by hand) -->

| Group | Leaf commands | Routed to Rust | Python only |
|---|---:|---:|---:|
| `analyze` | 2 | 0 | 2 |
| `backup` | 1 | 1 | 0 |
| `ci` | 1 | 0 | 1 |
| `client` | 10 | 7 | 3 |
| `config` | 2 | 2 | 0 |
| `design-brief` | 6 | 5 | 1 |
| `diagnostics` | 2 | 2 | 0 |
| `doctor` | 1 | 0 | 1 |
| `escalation` | 3 | 3 | 0 |
| `eval` | 9 | 1 | 8 |
| `files` | 4 | 4 | 0 |
| `gate` | 1 | 0 | 1 |
| `grader` | 2 | 1 | 1 |
| `mcp` | 6 | 2 | 4 |
| `migrate` | 3 | 0 | 3 |
| `milestone` | 5 | 4 | 1 |
| `prd` | 2 | 0 | 2 |
| `profile` | 4 | 4 | 0 |
| `project` | 15 | 8 | 7 |
| `projection` | 9 | 2 | 7 |
| `prove` | 1 | 0 | 1 |
| `pulse` | 1 | 1 | 0 |
| `repair` | 1 | 1 | 0 |
| `restore` | 1 | 1 | 0 |
| `restore-check` | 1 | 1 | 0 |
| `self-install` | 1 | 0 | 1 |
| `spool` | 5 | 1 | 4 |
| `status` | 1 | 1 | 0 |
| `task` | 4 | 4 | 0 |
| `update` | 1 | 1 | 0 |
| `usage` | 1 | 0 | 1 |
| `validate` | 1 | 0 | 1 |
| `verified-run` | 8 | 1 | 7 |
| `version` | 1 | 0 | 1 |
| `work-order` | 43 | 22 | 21 |
| **all 35 groups** | **159** | **80** | **79** |

<!-- cc-table:end -->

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

Routed by an exact entry (`ROUTED`, `ROUTED_WITH_ARGUMENTS`) in total: <!-- cc:routed_exact -->63<!-- /cc --> of <!-- cc:leaves -->159<!-- /cc --> leaf commands (`spool ingest`, the 13 `ds-queries` reads, these 8, the six local reads, the 22 authority doors, the six `work-order` doors, the three of the next section and the two `projection` paths above). The other <!-- cc:routed_prefix -->17<!-- /cc --> routed leaves are the `ROUTED_ARGS` prefixes of "Counts" above.

### What the DuckDB dependency would cost

Measured on Windows 11, release profile (fat LTO, stripped), `cargo build --release -p ds-cli` in a
clean target directory, then the same with `ds-cli` depending on `ds-analytics` and a reachable call
to `run_aggregation` (so the linker keeps it):

| | build | `ds-rs` |
|---|---|---|
| today | 3 m 32 s from clean | 16.2 MiB |
| with `ds-analytics` (bundled DuckDB) | +8 m 14 s on top (compiling DuckDB, then the LTO relink) | 54.6 MiB (+38.4 MiB, 3.4 times) |

Decision: do not add it. `analyze aggregate` is not routable byte for byte (its output carries a
wall-clock timestamp, above), so the cost would buy nothing today, and `ds-rs` is the binary every
launcher starts for every command (about 8 ms now): a 55 MiB executable is a worse cold start and a
larger download for every command that never touches DuckDB. If a later change makes the command
routable (a normalised comparison the operator accepts, or a clock injected through the environment),
add `ds-analytics` behind a cargo feature (`analytics`, off by default, on in the release build the
installer ships only if the size is accepted) rather than unconditionally.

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

## Routed: amend-boundary

`ds work-order amend-boundary ID --module-boundary PATHS --reason R` (both options required), same
argument contract and decline rules as above (`ds-doors/src/amend.rs`, parity `operator_parity.rs`, 20 scenario
steps; install check cases in `test_ds_rust_wo_routing.py`).

Python records `work_order.boundary_amended` and then writes the rebuilt description (`description`, `updated_at`)
straight onto the row with a bare connect: no migration, no projection tick, so the event waits in the spool and
only the schema check applies (`open_unmigrated`). A spool write that fails is the document's `event_emitted: false`
with `event_error` (untruncated, unlike `delete`); the row is still rewritten. Every new path must exist under the
work order's own project path (any repository under a container), checked by `ds-doors` `roots::resolve`.

Left to Python, before anything is written: a work order bound to a checkout (resolving it revalidates the checkout
against git history), and a project with no registered path (Python then judges the paths against its own
`--source-root`, which only it knows and which appears in the document).

Hand mutants: 27 run, 26 killed, 1 equivalent (empty parts of the comma list kept: an empty part is never missing
and never a boundary path, so it cannot reach the result).

## Routed: carry-over

`ds work-order carry-over ID --task T [--task T ...] --title TITLE --reason R` (all three options required;
`--task` repeats, argparse `action="append"`). The shared parser learned the append option for it: an option
whose name ends in `[]` may repeat and keeps every value in order (`Parsed::values`); every other option still
may not, and the router's table writes it `--task[]`.

`ds-doors/src/carry.rs`, parity `operator_parity.rs`: `operator_carry_over` (the refusals, a work order carried from
repeatedly, the repeat of a task already carried, the same id named twice, a record that lands on one side only, no
artifact table), `operator_carry_over_unfinished` (a repeat of a carry that is not finished, in every state, and of a
carry that went on to a third work order), `operator_carry_over_adoption` (a retry that adopts the copies an interrupted
carry made) and `operator_carry_over_records` (records written before each entry named its own destination or
reason, a record that is not JSON or not an object, a record with no destination), both recorded from the live Python
(`DS_GOLDEN=record`), plus the tests below that cannot be a recording.

It matches the Python of #1099, #1111 and #1124 (DEF-20), and each of those is a test here:

- A task lives on one work order: the carry record, not the task row, says whether it was carried, and a second
  carry of it is refused with where it went (`already_carried`). The work order's remaining count ignores `deleted`
  tasks, and the "not open" refusal names what each task is.
- The record is written on both work orders after EACH task moves, not once after the loop, and each entry names its
  own `carried_to` and `reason`; the original's record accumulates the earlier carries' entries (an entry written
  before entries named a destination is given the record's `carried_to` and `reason`). A failure on a later task
  returns the partial-destination advice naming what moved and what did not (`partial_advice`).
- The record lands BEFORE the task leaves the source (`task.deleted` is emitted only after it), and both writes are
  always attempted, each failure naming its cause; `record_failure_advice` says which side landed and so which repair
  applies (compared with the Python text for every combination of causes in
  `the_advice_after_a_carry_stopped_is_pythons_text`; the failing move cannot be reached through a home, so
  `carry_over_using` takes the move as a parameter, as Python's own test replaces `create_task`).
- A retry adopts the copy an interrupted carry made instead of making another (`orphan_copies`: a copy on a work order
  whose description says it was carried out of this one, that no record names, with the same title, description and
  criterion), creates no new work order when it finds one, and reports the adopted tasks under `adopted`.
- A task is matched to a record by its own id, so a chain (A to D to E) keeps both links, and the "Already carried"
  refusal says, per task, what `carry-repair` will do: `--apply` for a task it will finish, `--apply
  --include-unrecorded` when only the destination's record names it, `task-done` for an open row whose copy is gone,
  and no command for a deleted row whose copy is gone (`carry_stuck.rs`, the read half of `find_stuck_carries`).
- The whole carry runs under `<authority>.carry.lock`, one holder at a time, 60 seconds of waiting, polled every 50 ms
  (`CarryBusy` in Python is the `another carry-over is in progress: ...` refusal). Python takes the lock with
  `msvcrt.locking` on byte 0 (Windows) or `flock` (elsewhere); Rust takes `File::try_lock`, which is `LockFileEx` on the
  whole file (Windows, a range that includes byte 0) or `flock`, so a Rust carry and a Python carry exclude each other.
  That the two exclude each other across processes is checked in
  `tests/install_checks/test_ds_rust_wo_routing.py::test_a_python_carry_lock_holder_makes_a_rust_carry_wait`.

Not routed, and still Python: `ds work-order carry-repair` and the stuck-carry listing of `ds work-order reconcile`
(#1111; `carry_stuck.rs` ports only the read the refusal advice needs, not the repair or the drift check). Neither shares a code path with `carry-over` beyond the lock and the record, and the repair is a one-off for
carries made before #1099.

The writes are in Python's order, because the document's recovery advice describes what a failure part way leaves: the
new work order (`work_order.created`, projected), then for each task a re-created task (`task.created`, no criterion
floor: it is a move), the original's `task.deleted` event (stamped when it is written, after the new work order has
ticked the projection, so it is applied) with a projection tick, and the `carry_over` report artifact on both work
orders. The reference run uses `create_work_order` and `create_task` through the Rust ports of #1060, so the new ids
come from the same counter in the same order. Opens through the migrating gate (`Stderr::Exact`), like the other doors.
A spool that cannot be written is the document's `warnings` / `unrecorded_deletions` (`ok` still true; checked against
the real CLI by hand), and a record that cannot be stored is the long recovery text (`ok` false).

Left to Python before anything is written: a work order whose type is not one of the built-in types (the new work
order copies it, and whether a pack declares it needs the pack manifests, as for `create`). Divergences: a database
failure AFTER the first write that Python does not catch is a traceback there (exit 1, nothing on standard output);
Rust cannot decline then (Python would carry the tasks a second time), so it answers an `ok: false` document naming the
work order it created; and the text of an operating-system error opening or locking the lock file differs (Python
quotes `[Errno N]`, Rust the system message), the refusal being the same document.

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
   deleted. `ds-store`, `ds-projections` and `ds-analytics` have golden fixtures too (`rust/README.md`, "Golden
   fixtures"); the live-Python parts left are the ones its introduction names in `ds-authority`, `ds-doors`
   and `ds-checks`.
3. The creation guard (`assert_may_create_database`) is Python's. Either Rust ports it (then the
   "no authority" decline goes away) or the ingest in a fresh home stays a Python path.
4. Other Python code imports `spool.ingestor` directly, not through `ds`; routing `ds spool ingest`
   does not retire it, and those callers must move to the Rust path first. The importers (a grep of
   `from spool.ingestor import` outside `tests/` and `rust/`):
   - `ingest` / `ingest_pending`: `core/projections/runner.py` (the projection tick flushes the spool
     first), `core/telemetry/session_gate.py`, `core/telemetry/session_usage.py`,
     `interfaces/cli/ds_spool.py` (the `ds spool ingest` command the router answers),
     `scripts/spool_restore.py`;
   - `_write_to_dual_canonical`, a private writer: `core/event_store/event_store.py` (two call sites).
   The gate `rule4-ingestor-sole-event-writer` also names `spool/ingestor.py` by path, so
   deleting the file means changing that gate in the same change. Installs made with `--no-ds-rs`
   have no Rust binary, so the Python ingestor cannot go while they are supported.

Until then Python stays the reference for every component, and nothing is deleted.

## Plan: the remaining groups (`eval`, `pulse`, `grader`, `prove`, `ci`, `analyze`, `mcp`, `verified-run`)

The router carries exactly one flag (`--home`) and no positional, so the first constraint on every
leaf is the argument shape: a command with `--refresh`, `--eval-id`, `--runs-home`, `TARGET_PATH`,
`RUN_ID` or `NAME` cannot be routed however well Rust answers it, because the router would have to
reproduce argparse (abbreviations, `--flag=value`, order). Most of the leaves below take one. The
change that unlocks them is in the router, not in these groups: a per-route grammar in `ROUTED`
(the flags and positionals one route accepts, each spelling Rust answers) checked by
`test_ds_rust_routing.py` against argparse's own accepted set. Until it exists these leaves can be
ported but not routed; none of them has been, because a port nothing calls is not a cutover step.

Classes: (a) local logic over the authority, the docstore or files, portable and routable once the
shape allows; (b) needs git, `gh`, the network, Docker, WSL or a model provider: only the pure parts
are portable, the command declines; (c) too large for one change: a plan follows.

### Leaf by leaf

| Command | Class | Shape | Verdict |
|---|---|---|---|
| `pulse` | a | none | DONE, routed |
| `pulse --refresh` | b | flag | `pulse_collector.py` (904 lines) runs git, `gh`, an HTTP memory search and writes the snapshot; the display half is ported |
| `grader profiles` | a | none | DONE, routed |
| `grader profiles --grader-profile X` | a | flag | the same resolution with a CLI override; needs the router grammar |
| `grader probe` | b | flag | spawns each role's provider with one question; declines forever |
| `eval baseline` | a | none | DONE, routed |
| `eval baseline --live` | b | flag | spawns `claude`; declines forever |
| `eval compare --eval-id X` | a | flag | one row of `ds_eval_baselines` (version `1.0.0`); needs the router grammar |
| `eval list [--skill --evals-dir]` | a | flags | loads `<source_root>/evals/*.json` (`core/eval/schema.py`, 125 lines); the source root is wherever the Python package sits, which Rust cannot know, so it needs `--source-root`/`DREAM_STUDIO_SOURCE_ROOT` handling beside the grammar |
| `eval registry list [--type]`, `eval registry show ID`, `eval queue show`, `eval queue aggregate` | a | none or flag | pure SQL over `eval_registry` and the canonical events, but Python reaches the authority through `DatabaseRuntime.get_instance()`, whose first use sets `journal_mode=WAL` and runs `run_migrations` (the released-version gate, the pre-migration backup, the lost-authority refusal). They are routable only after `ds-store` carries those guards (`rust/README.md`, "What `ds-store` does not do yet") or the port can prove the authority is already at the code's schema |
| `eval run` (fixture mode), `eval run --live`, `eval queue run` | b/c | flags | fixture mode scores recorded events against a case with `core/eval/{runner_process,runner_outcome,matcher,schema,baseline}.py` (about 1,000 lines) and updates the baseline; `--live` and `queue run` spawn `claude` and decline forever |
| `prove` | b | flag (`--json`, `--keep`) | builds a scratch home, runs Python's in-process close engine and prints the temporary directory it used, so its bytes differ run to run even in Python and no router test can compare them. It demonstrates two properties of the Python engines; once `ds-doors close` is the engine the demonstration is a Rust integration test (`ds-doors/tests/close_parity.rs` already runs the originating-symptom gate), and the command retires with the Python |
| `ci watch` | b/c | flags | `gh run list/view` (the status half is ported: `ds_checks::main_ci`), then `core/health/main_ci_watch.py` (223 lines: `work_orders_awaiting_ci`, `failing_node_ids`, `runnable_nodes`, `remediation_task`, `nodes_already_filed`) and three doors: `close_work_order` and `create_task` are ported (`ds-doors`), `advance_work_order` to `ci_issues` is not |
| `analyze intake PATH [--persistent]` | c | positional, flag | `core/projects/intake.py::register_project_for_intake` calls the project register door (`core/projects/mutations.py`, not ported), writes a `.dream-studio-project` marker and prompts on a terminal |
| `mcp token`, `mcp client list` | a | none | DONE, routed (only when a token exists: Python mints one with `secrets`) |
| `mcp token --rotate`, `mcp client add/revoke/rotate` | a | flags, positional | `auth.py` writers; output carries a random token and the clock, so the router test can compare only the shape; need the grammar and a random source (`getrandom`) |
| `mcp serve [--host --port]` | c | flags | see "The MCP server" |
| `verified-run capabilities` | a | none | DONE, routed |
| `verified-run marker PATH [--json]` | a | positional, flag | `core/verified_runs/marker.py` (123 lines) |
| `verified-run list`, `show RUN`, `approve RUN`, `promote RUN` | c | flags, positional | see "The verified-run record" |
| `verified-run start ...` | b | flags | clones the repo, runs a provider in Docker or WSL, runs checks; declines forever. The pieces that are pure are already native (`ds-native`: containment, AST, repo map, context, egress) |
| `verified-run serve` | c | flags | the run HTTP API, `integrations/run_api/app.py` (451 lines); same transport as the MCP server |

### The MCP server (`mcp serve`)

A Rust server is in scope, but it is the last step of the group, not the first. What is there:
`integrations/mcp/auth.py` (286 lines: the token file, named clients, `authenticate`),
`server.py` (254: JSON-RPC `initialize`, `ping`, `tools/list`, `tools/call`, argument validation with
`jsonschema` Draft 2020-12, the error codes), `app.py` (69: `POST /mcp` with a bearer check, `GET
/health`, the 401/400/202 answers) and `tools.py` (894: 17 tools). The tools are what block it. The
contract (`docs/contracts/mcp-server-contract.md`) is the reason this is not "read-only" any more:
`ds_project_create`, `ds_milestone_create`, `ds_work_order_start|task_start|task_done|create|add_task|close|advance|board_mutate`
call Python's engines, and `ds_work_order_list|tasks`, `ds_gate_check`, `ds_project_list|state|status`
and `ds_doctor` read models Rust has not ported (`ds-doors` and `ds-authority` cover the work-order
ones; project, milestone, `doctor` and the board are not there). `tools/list` must return every
schema, so a server that answered only some tools would break the contract; a half-Rust server would
have to proxy the rest to Python, which is a new interface, not a port.

Order, each step a separate change with its own test:

1. DONE here: the auth reads (`mcp token`, `mcp client list`).
2. `auth::authenticate`, the writers (`add_client`, `rotate_client`, `revoke_client`, `rotate_token`) over
   a `getrandom`-backed `token_urlsafe`/`token_hex`, `_credential_hash` (SHA-256 over the UTF-8 bytes with
   `surrogatepass`; `sha2` and `getrandom` are already in `Cargo.lock`). Parity: the
   file documents compared as `json.dumps(indent=2, sort_keys=True)` with the token and clock masked.
3. `server::handle_message` as a pure function over `serde_json::Value` with the tool table injected:
   `initialize` (protocol `2026-03-26`, server name and the studio version), `ping`, `tools/list`, the
   `tools/call` envelope (unknown tool, non-object arguments, schema problems worded as
   `jsonschema` words them, capability refusal, the manifest-changed warning), and `-32601`/`-32600`.
   Parity: a golden corpus of requests recorded from Python's `handle_message` (the function has no
   transport dependency) with the identity and the tool handlers stubbed on both sides.
4. The tool schemas and descriptions as data (`tools_manifest.json`, generated from `TOOLS` by a
   `rust/tools` script and compared by `DS_GOLDEN=check`), so `tools/list` is byte-equal before any
   handler exists.
5. The handlers, in the order their libraries are ported: `ds_work_order_*` and `ds_gate_check` (the
   doors exist), then the project, milestone and `doctor` reads and writes with their groups.
6. The transport: `POST /mcp`, `GET /health`, `--host/--port`, the stderr token messages. A blocking HTTP
   server on `std::net` is enough for a loopback listener (the `ds-native` egress proxy is one); `hyper`
   or `axum` only if the HTTP surface grows. Contract test: start Python's `ds mcp serve` and `ds-rs`
   on two ports against identical homes, replay one request corpus (no token, a bad token, root token,
   a read-only client, a client with a capability, malformed JSON, a notification, every method, every
   tool with valid and invalid arguments) and compare status, headers that matter (`WWW-Authenticate`,
   content type) and body bytes.
7. Only then add `("mcp", "serve")` to the launchers' list: a long-running server cannot decline
   mid-request, so there is no per-request fallback to Python; the choice is made once, at start.

### The verified-run record (`list`, `show`, `approve`, `promote`)

All four read `<runs-home>/records/<run>/evidence.jsonl`, a hash-chained record. The chain and the
view are one dependency stack, bottom first:

1. `core/verified_runs/evidence.py` (566 lines): canonical JSON (`sort_keys`, `(",", ":")`,
   `ensure_ascii=False`), SHA-256 chain from the genesis `0*64`, `read_record(path, expected_head)`
   with its `tampered` and `unreadable` verdicts and the `ChainReport` wording. Parity: records
   written by Python's `EvidenceStore` (intact, one byte changed, an entry removed, reordered,
   truncated at the end with and without an anchor, an entry that is not JSON, a lone surrogate).
2. `core/verified_runs/review.py` (515 lines): `build_view` (claim evaluation, the verdict section,
   `LIMITS`) and `render`. Parity: `RunView.as_dict()` and `render()` over the same records.
3. `ds verified-run list` (no flag) and `show RUN` over (1) and (2): the printed forms and the JSON
   envelope (`_print_json`, `default=list`).
4. `core/verified_runs/owner.py` (542 lines) for `approve` and `promote`: the owner-action refusals,
   the approval records (`approvals.py`, 141) and the branch move, which runs git. Only the
   refusal and listing halves are pure; moving the branch is class (b).

Before step 3, the only routable case is `list` with no `records/` directory (it prints `no runs
recorded`), which is not worth a route of its own.

### What is not worth porting

`prove` (above), the live halves of `eval` and `grader probe`, and `verified-run start` need a model, a
container or a clone, and stay Python until the harness launches them. They decline; they do not diverge.

## Appendix: lifecycle doors

`ds [--home H] work-order start`, `task-start`, `task-done`, `create`, `add-task` and `close` route to
`ds-rs ds` (crate `ds-doors` for the doors; `ds-cli/src/compat_work_order.rs` for the command).

`close` is the same mechanism with two more requirements. It runs the gate roster, which runs
TEST-CHECKs, `git` and `gh`, so Rust needs the interpreter Python would run a bare pytest target
with: the router hands over its own (`DS_ROUTER_PYTHON`, set to `sys.executable` beside
`DS_ROUTER_CODE_ROOT`), and without it Rust declines. It refuses, exit 78 with nothing read or
written, every flag it does not carry (`--force`, `--skip-verify`, `--owner-answer`,
`--accept-structure`, `--message`, `--planning-root`), and (from `ds-doors`) a work order bound to a
checkout, a pack-declared type, a non-exempt work order with no stored review verdict (Python would
launch LLM graders inline; this is never run against Python by the tests), an originating symptom
whose check would search a commit diff, and a column of a kind the port does not read. Every other
outcome is answered, including a gate failure, a TEST-CHECK that fails, a phase refusal, and the
close that happens (its `[criteria]` line and next-work-order block on standard error, which Python
prints after the document only when the close happened). The advisory `main_ci` read and the
`.planning` directory (`./.planning`, from the router's working directory) are as in Python.

The three things that kept them off the list are decided as follows.

**Event ids and timestamps in the output.** They stay in the output, and the comparison is what
changed. `tests/install_checks/test_ds_rust_work_order_routing.py` runs every command through
Python and through `ds-rs ds` against the SAME home path (restored from a pristine copy between
the two), so every path printed is equal, and compares stdout, stderr and the exit code byte for
byte, every table of the authority (the canonical events and the `business_*` rows), the spool
files and the files left in the home. The only normalization is `Normalizer`: a uuid becomes
`<uuid-N>` (N by first appearance in the commands' own output, so one id in two places stays one
id) and a timestamp inside the test run's window becomes `<time>`; seeded timestamps and every other
byte compare as they are. The normalizer has tests, and mutants of its inputs that must change the
comparison. The first byte comparison found a real divergence the doors' own parity tests (which
compare parsed JSON, so key order did not count) could not: the three `--accept-structure`
refusals of `start` printed `work_order_id` before `error`; fixed in `ds-doors`.

**`--home`, the source root, the installed packs.** Python resolves them from the interpreter's
code root, which Rust cannot see, so Rust answers only when the router (the Python entry, which can)
says so: it hands over its code root in `DS_ROUTER_CODE_ROOT` after checking that no pack catalog
can be in play (`DREAM_STUDIO_CATALOG_ROOT`, a `packs.yaml` in the code root, an importable
`dream_catalog`). Rust re-checks the first two, requires `--home` (an installed app defaults to a
home recorded in its venv), takes the source root from `DREAM_STUDIO_SOURCE_ROOT` else the router's
code root, and requires an authority Python would not migrate on connect (applied schema version at
least the shipped `.released_version`, at most the newest migration file, no activation file).
Through a launcher that skips Python (`ds.cmd`, `ds`, `ds.ps1`: `ds-rs ds ARGS` first) there is no
router, `DS_ROUTER_CODE_ROOT` is unset, and every one of these commands declines to Python; giving
the launchers the code root is a launcher change (#1032) and is not made here.

**Bound checkouts and pack-declared types.** Rust declines (exit 78, before it has written or
printed anything) a start with `--checkout`, a start run from another checkout of the project's
registered repository (the case Python binds), `task-done` on a bound work order, any work order
type that is not one of the ten built-ins (start of one; `create --type` of one, which argparse
would also refuse if undeclared), and `add-task --scaffold-test`, `--planning-root`, abbreviated or
repeated flags, empty values, values that read as flags, any other global flag, and any verb not
listed. Python then answers with the same arguments. A real refusal (a closed work order, a short
description, an admission refusal, an unknown task) is answered by Rust and reproduced exactly,
with its exit code 1.

What is not the same as Python, deliberately and visibly:

- Python's tick also refreshes the DuckDB read store (`state/aggregate_metrics.db`, and installs the
  `sqlite_scanner` extension on first use); Rust does not. It is a derived store the next derive
  rebuilds; no reader of it was compared (UNVERIFIED), the SQLite rows were.
- A door that fails after it started (a locked or corrupt authority) prints, on standard error, the
  JSON document `ds.py` prints for a raised `RuntimeError`/`sqlite3.Error` and exits 1; the message
  of a SQLite error is the engine's own and is not compared beyond "database is locked"-style text
  (UNVERIFIED). Python's `PackManifestError` line (a broken manifest) is the one failure Rust
  cannot see; the router's catalog check keeps a manifest in play on Python.
- The Python reference prints `RuntimeWarning: [migration-safety] Migration N is unreleased` on
  standard error while the shipped migrations are ahead of `.released_version`; Rust has no such
  runner, so the test sets `PYTHONWARNINGS=ignore` for both.

No Python module becomes deletable because of these routes: the doors' Python (`core/work_orders`)
is still the reference for every case Rust declines and for everything the other work-order
commands call.

## Appendix: authority doors

`ds --home H <group> <command> ...` for thirty leaf commands of `project`, `client`, `milestone`,
`profile`, `design-brief` and `task` is answered by the crate `ds-doors` (twenty-two of them routed by `ds-rs ds`;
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
`rust/ds-doors/tools/door_reference.py`, door `ds`, which runs `interfaces.cli.ds.main`).

| Group | Answered by the crate (the routed ones; read verbs in italics are routed by `ds-queries`) | Left on Python, and why |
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
- the authority is not at the schema the doors were ported against (`cli::HEAD_SCHEMA`, 164): Python's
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
root, call the grader and write events. `work-order close` (routed, see the appendix above) is the
one caller; the checks themselves are no Python module's replacement and none becomes deletable
because of them. `rust/README.md` ("What `ds-checks` does not do yet") lists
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
