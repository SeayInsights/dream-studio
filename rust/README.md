# Rust port

The Rust port of the Dream Studio authority layer, built from the database up. Python
stays the reference: every Rust component is tested for parity against the Python
implementation it replaces, and a component is only counted as ported once that parity
test exists and can fail. For `ds-events`, `ds-spool` and `ds-authority` the reference answers
are frozen golden fixtures (see "Golden fixtures"); the other crates still run live Python.

## Crates

| Crate | Ports | Python reference | Parity test |
|---|---|---|---|
| `ds-store` | migration runner, schema inspection | `core/config/sqlite_bootstrap.py` | `ds-store/tests/parity.rs` builds one database with each runner from the shipped migrations and compares schema version and every `sqlite_master` row |
| `ds-events` | dual-canonical event writer, correlation ids, routing registry, `canonical_events` reader, the validation gate in front of the writer (`EventStore.write_event`) | `spool/ingestor.py` (`_write_to_dual_canonical`), `core/correlation/composer.py`, `config/event_type_registry*.py`, `core/event_store/event_store.py` (`query_events`, `write_event`) | `ds-events/tests/parity.rs` writes the same envelopes with the port and compares every row by column and storage class with what Python wrote (a golden fixture), then reads back through both; `routes.json` is regenerated from Python and compared in `DS_GOLDEN=check`; `ds-events/tests/validator_parity.rs` runs events through the port and compares verdict and error list with Python's validator's, and compares about 44,900 timestamp spellings and 28 UUID spellings with the verdicts of the exact Python expressions |
| `ds-spool` | spool writer (atomic write, defaults, required payload keys), the claim/ingest state machine with its failure filing, stale-session cleanup | `spool/writer.py`, `spool/ingestor.py` (`ingest`, `_process_one`, `_write_to_raw_sqlite`, `_move_to_failed`, `_cleanup_stale_sessions`) | `ds-spool/tests/parity.rs` runs the same inbox through the port (migrated and empty database) and compares every file under the spool root, every failure reason, and the raw and dual-canonical rows with what Python's ingest left (golden fixtures); also a locked database, an unusable database, session cleanup, and the writer byte for byte |
| `ds-authority` | work-order status vocabulary and transition table (with the refusal sentences), and the event-to-row replay of `business_work_orders` / `work_order_dependencies`, `business_milestones`, `business_tasks` (with project-key resolution), `business_projects`, `business_clients` and `business_design_briefs`, and the `execution.*` event projection into `execution_events` | `core/work_orders/task_status.py`, `core/work_orders/models.py`, `core/projections/{work_order,milestone,task,project,client,design_brief}_projection.py`, `core/projects/attribution.py` | `ds-authority/tests/parity.rs` runs the same canonical events, on the same clock, through `apply_event_at` into a head-schema database and compares every row by column and storage class plus each event's return value with what `WorkOrderProjection` did (golden fixtures); every status pair is compared against Python's `transition_refusal` |
| `ds-projections` | the projection engine: cursor-based dispatch of canonical events to the six projections `ds-authority` implements (in `sync_tick` order), the retry queue with exponential backoff, the dead letter, and full rebuild | `core/projections/framework*.py` | `ds-projections/tests/parity.rs` runs a 15-step plan of event inserts, engine cycles and rebuilds through the Python `ProjectionEngine` and the port on a fixed clock per step, and compares each step's results plus every engine and projection table; the six declarations (types, tables, retry policy) are compared too |
| `ds-cli` | one clap command line over the crates above (and `ds-rs ds ...`, the Python `ds` invocations the launcher may route to Rust; see `CUTOVER.md`): `db`, `events`, `spool`, `projections`, `ast`, `repo-map`, `context`, `egress` (it replaces the three hand-parsed binaries the crates used to carry) | `ds` CLI surface, in part | `ds-cli/tests/smoke.rs` migrates a database, spools three events, ingests, projects (including a retry), queries, submits an invalid event, rebuilds and checks an error exit, with no Python; CI runs it against the stripped release build too |
| `ds-native` | contained execution: a command under a wall-clock limit and a memory limit, with its output captured and capped, and no process left alive when it ends. Windows uses a Job Object (the child starts suspended, joins the job, then resumes, so it cannot spawn first); Unix uses a session of its own, `RLIMIT_AS` and a group kill | none: new for the verified-run harness, whose `isolation.py` is clone-based | `ds-native/tests/contain.rs` runs real processes (the test binary re-executes itself as the child): exit code, kill at the limit, a grandchild killed with its parent, an orphan killed after a normal exit, output cap with a chatty child, memory limit (not macOS, whose kernel ignores `RLIMIT_AS`). The same crate reads source with tree-sitter: `ast` lists the functions of a Python, JavaScript, TypeScript or Rust file (qualified names, lines, parameters, three hashes that ignore what does not change behaviour), scores structural similarity and diffs two versions (added, removed, changed, renamed, docs-only), and `repo_map` walks a tree honouring `.gitignore` with a per-file cache. `context` builds a bounded packet for one function from the map: its source, the definitions of the names it calls (every candidate when two functions share a name; names defined nowhere are listed bare), and its callers, each part capped and reporting how much it left out | `core/verified_runs/pyfunctions.py` (Python; the other languages are new) | `ast_units.rs` (per-language cases, a table of 20 Python pairs validated against `pyfunctions`), `ast_parity.rs` (every tracked Python file outside `tests/`: the same functions, lines and parameters, and the same duplicate groups as `pyfunctions`; hashes are not byte-equal because the trees are tree-sitter's, so what is compared is which functions are the same), `repo_map.rs` (ignore rules, errors listed not dropped, cache hit, miss by time, miss by size, corrupt cache). `egress` is a forward proxy for a contained process: only listed hosts and ports, never a loopback or private address (checked on the address it connects to, so a name that resolves differently the second time cannot get past), `CONNECT` tunnels traced by host, port and bytes, plain HTTP traced by method, host, path without its query and status; no header value or query string reaches the trace | none: new for the verified-run harness | `tests/egress.rs` against real sockets (forwarding, body, refusal never contacts the origin, port list, 15 private ranges, tunnel byte counts, malformed / oversized / chunked requests, secrets absent from the trace, connection limit, stop), 44 hand-made mutants of the policy and parser all killed |
| `ds-analytics` | the DuckDB analytics store: its schema (rollup tables, `events_fact`, the read-model views, the pricing reference) `derive_events_fact` from the SQLite dual canonical events, and `run_aggregation` (the rollups from `studio.db`) | `core/analytics/duckdb_store.py`, `core/analytics/aggregate_metrics.py` | `ds-analytics/tests/parity.rs` runs one scripted history (including a malformed trace, column-over-trace precedence, a late older event, a deleted event and a rebuild) through Python and the port and compares every fact row and every view as text after each derive; `analytics_ddl.json` is regenerated from Python and compared; the native-store header check is compared on five files; `ds-analytics/tests/aggregate.rs` runs `run_aggregation` through both in five scenarios (a second run over changed data, an empty source, a missing source table, a constraint violation, an unreadable source) and compares the summary and every rollup table |

## Use

```text
cd rust
cargo test                       # unit tests, plus parity when a Python >= 3.11 can import `core`
cargo run -p ds-cli -- db migrate --db /tmp/studio.db --migrations ../core/event_store/migrations
cargo run -p ds-cli -- db schema-dump --db /tmp/studio.db
cargo run -p ds-cli -- spool write --root /tmp/spool event.json
cargo run -p ds-cli -- spool ingest --root /tmp/spool --db /tmp/studio.db
cargo run -p ds-cli -- projections run --db /tmp/studio.db
cargo run -p ds-cli -- events query --db /tmp/studio.db --type 'client.%'
cargo build --release -p ds-cli  # lto, stripped: target/release/ds-rs
```

`DS_PYTHON` selects the interpreter the live-Python parity tests use (`ds-store`,
`ds-projections`, `ds-analytics`). Without one, they print why they skipped and pass, so a
machine with only a Rust toolchain can still run `cargo test`. The `ds-events`, `ds-spool` and
`ds-authority` parity tests need no Python at all.

## Golden fixtures

The parity tests of `ds-events`, `ds-spool` and `ds-authority` compare the port to answers
recorded once from the Python reference and committed under each crate's `tests/golden/`, not to
a live interpreter, so the Python modules can be removed without taking the tests with them. The
`ds-golden` crate holds the mechanism: a fixture stores the answer and a digest of the inputs
it was recorded for, so a scenario edited without re-recording fails loudly instead of
comparing against an old answer, and a changed Rust output fails the comparison naming the
first path that differs.

```text
cargo test -p ds-events -p ds-spool -p ds-authority   # replay: reads the fixtures, no Python
rust/tools/regen-golden.sh                            # record: run the Python reference, rewrite the fixtures
rust/tools/regen-golden.sh check                      # fail if a committed fixture differs from the live reference
```

Re-record when a scenario changes (the digest check tells you) or when the Python behaviour
changes on purpose, and review the fixture diff. CI runs `check` while the Python modules exist.
The generated tables the port reads (`routes.json`, `required_keys.json`) are regenerated by the
same script and compared in `check`.

## What `ds-store` does not do yet

It ports the schema contract, not the policy around it. Not ported, and still Python's job:
the live-authority guards (released-version gate, pre-migration backup, refusing to create
an authority where one was lost) and the partial-fixture error tolerance for databases that
predate the 142 baseline. The crate's module documentation lists the exact differences.

## What `ds-events` does not do yet

It ports the dual-canonical writer, the `canonical_events` reader and `EventValidator.validate`
(`validator.rs`), and `EventStore.write_event` puts the validator in front of the writer and emits
`event.validation.failed` (`store.rs`; the Python log call is a no-op). The failure event's `errors`
list carries the validator's wording, which differs for schema failures. `ds-events/README.md`
lists the deliberate differences.

## What `ds-authority` does not do yet

It ports the work-order, milestone, task, project, client and design-brief projections and the
transition table. Not ported: the projection engine (cursoring, retries, rebuild), the authoring doors that emit the events (`ds work-order create/start/close`), the
close gates, and the artifact and evidence tables. A value Python could bind but that is not
text where an id is expected (an integer `work_order_id`) is refused with an error instead of
stored, and event timestamps are not validated. A dict or list used as a column value is
refused before binding, where Python's sqlite3 raises `ProgrammingError`; the parity harness
treats the two as the same refusal.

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

Containment, the AST functions, the repo map, context packets and the egress proxy are written. The proxy does not decrypt TLS, so an HTTPS request shows as a tunnel (host, port, bytes), never its path or status; it is not wired into a container yet: the Python harness does not start it, and the provider container still has its Docker bridge network. Call matching is by name only, not by type or import, so a packet over-reports callers where names collide; there is no Python reference to compare against, only the unit tests. Not written: the Ollama/stream-json telemetry parsers, copy-on-write isolation, and the C/C++ shims
(the Win32 Job Object and POSIX calls are made from Rust directly, which leaves nothing for a shim to
do). Nothing in the Python harness calls `ds_native::contain`, `ds_native::ast` or
`ds_native::repo_map` yet; `ds-rs ast` and `ds-rs repo-map` are the way in. `KILL_ON_JOB_CLOSE` is the
Windows backstop for a parent that dies before it calls `TerminateJobObject`; no test kills the
parent, so that flag is not exercised. On Unix the group kill after a normal exit trusts that the
child's pid has not been reused as another process group in that instant. A function nested in
another is part of the outer one, and a file with a syntax error is refused whole (the repo map lists
it with the error), as Python's does. A file nested deeper than 1,500 levels is refused as Python's
parser refuses one that overflows its recursion limit.

## Cutover

`CUTOVER.md` surveys every `ds` command against the Rust surface, describes the routing mechanism (`interfaces/cli/ds_route.py`, `DS_RS_BIN`, `DS_FORCE_PYTHON`, `ds --which-impl`) and lists what blocks deleting each Python module. One command routes today: `ds spool ingest`.

## Next

In order: the DuckDB mirror and the token attribution, the session
harvester, then the rest of the CLI surface (`work-order`, `project`, the close gates) and the PyO3 bindings. Each gets its own crate (or module) and its own parity test
before the Python module it replaces is removed.
