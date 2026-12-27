# Rust port

The Rust port of the Dream Studio authority layer, built from the database up. Python
stays the reference: every Rust component is tested for parity against the Python
implementation it replaces, and a component is only counted as ported once that parity
test exists and can fail.

## Crates

| Crate | Ports | Python reference | Parity test |
|---|---|---|---|
| `ds-store` | migration runner, schema inspection | `core/config/sqlite_bootstrap.py` | `ds-store/tests/parity.rs` builds one database with each runner from the shipped migrations and compares schema version and every `sqlite_master` row |
| `ds-events` | dual-canonical event writer, correlation ids, routing registry, `canonical_events` reader | `spool/ingestor.py` (`_write_to_dual_canonical`), `core/correlation/composer.py`, `config/event_type_registry*.py`, `core/event_store/event_store.py` (`query_events`) | `ds-events/tests/parity.rs` writes the same envelopes with both into two databases and compares every row by column and storage class, then reads back through both; `routes.json` is regenerated from Python and compared; `ds-events/tests/validator_parity.rs` runs events through both validators and compares verdict and error list, and compares about 44,900 timestamp spellings and 28 UUID spellings with the exact Python expressions |
| `ds-authority` | work-order status vocabulary and transition table (with the refusal sentences), and the event-to-row replay of `business_work_orders` / `work_order_dependencies` | `core/work_orders/task_status.py`, `core/work_orders/models.py`, `core/projections/work_order_projection.py` | `ds-authority/tests/parity.rs` runs the same canonical events, on the same clock, through `WorkOrderProjection` and `apply_event_at` into two head-schema databases and compares every row by column and storage class plus each event's return value; every status pair is compared against `transition_refusal` |

## Use

```text
cd rust
cargo test                       # unit tests, plus parity when a Python >= 3.11 can import `core`
cargo run -p ds-store -- migrate --db /tmp/studio.db --migrations ../core/event_store/migrations
cargo run -p ds-store -- schema-dump --db /tmp/studio.db
```

`DS_PYTHON` selects the interpreter the parity test uses. Without one, the parity test
prints why it skipped and passes, so a machine with only a Rust toolchain can still run
`cargo test`.

## What `ds-store` does not do yet

It ports the schema contract, not the policy around it. Not ported, and still Python's job:
the live-authority guards (released-version gate, pre-migration backup, refusing to create
an authority where one was lost) and the partial-fixture error tolerance for databases that
predate the 142 baseline. The crate's module documentation lists the exact differences.

## What `ds-events` does not do yet

It ports the dual-canonical writer, the `canonical_events` reader and `EventValidator.validate`
(`validator.rs`). It does not yet put the validator in front of the writer: `EventStore.write_event`
validates, logs the failure and emits `event.validation.failed`, and that wrapper is still
Python's. `ds-events/README.md` lists the deliberate differences.

## What `ds-authority` does not do yet

It ports the work-order projection and the transition table. Not ported: the milestone,
task, project and design-brief projections, the projection engine (cursoring, retries,
rebuild), the authoring doors that emit the events (`ds work-order create/start/close`), the
close gates, and the artifact and evidence tables. A value Python could bind but that is not
text where an id is expected (an integer `work_order_id`) is refused with an error instead of
stored, and event timestamps are not validated.

## Next

In order: the remaining projections (milestone, task, project) and the engine around them, the
the `write_event` wrapper that puts the validator in front of the writer, then the spool ingestor. Each
gets its own crate (or module) and its own parity test before the Python module it replaces is removed.
