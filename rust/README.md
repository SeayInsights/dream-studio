# Rust port

The Rust port of the Dream Studio authority layer, built from the database up. Python
stays the reference: every Rust component is tested for parity against the Python
implementation it replaces, and a component is only counted as ported once that parity
test exists and can fail.

## Crates

| Crate | Ports | Python reference | Parity test |
|---|---|---|---|
| `ds-store` | migration runner, schema inspection | `core/config/sqlite_bootstrap.py` | `ds-store/tests/parity.rs` builds one database with each runner from the shipped migrations and compares schema version and every `sqlite_master` row |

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

## Next

In order: the event store reader and writer (`core/event_store/`), then the projections
(`core/projections/`, `projections/core/`), then the spool ingestor. Each gets its own crate
and its own parity test before the Python module it replaces is removed.
