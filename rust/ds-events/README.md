# ds-events

Rust port of the two ends of the Dream Studio event store:

| Rust | Python it ports |
| --- | --- |
| `writer::write_dual_canonical` | `spool.ingestor._write_to_dual_canonical` |
| `correlation::extract_correlation_ids`, `compose` | `spool.ingestor._extract_correlation_ids`, `core.correlation.composer.compose` |
| `routes` + `routes.json` | `config/event_type_registry*.py` |
| `reader::query_events` | `EventStore.query_events` |
| `pyjson::dumps` | `json.dumps` (the stored `trace`/`payload` text) |

The Python is the specification. `tests/parity.rs` writes the same envelopes with both,
into two databases, and compares every row by column and SQLite storage class; it reads
back through both and compares the events.

```
cargo test -p ds-events                          # from rust/
ds-rs events write --db studio.db --event e.json
ds-rs events query --db studio.db --type 'work_order.%' --limit 20
```

## routes.json is generated

`py rust/ds-events/tools/gen_routes.py` rewrites it from the Python registry. A parity test
regenerates it and fails when the checked-in copy is stale.

## Not ported

- The Python `_log_validation_failure` call, which is a no-op there. `store::EventStore` is
  `write_event`: validate, refuse an invalid event and emit `event.validation.failed` for it
  (not for a failure event itself). The emitted event's `errors` list uses the Rust validator's
  wording for schema failures, and its id and timestamp are random and clock-bound on both sides.
- Where the validator differs from Python (`validator.rs` lists them): the wording of a JSON
  Schema failure; ISO week dates and a non-ASCII separator in `timestamp` (rejected here,
  accepted by `datetime.fromisoformat`); non-ASCII digits in an `event_id`; and a non-string
  `event_id`, `timestamp` or `event_type`, where Python raises and this returns an error.
- Ids that are floats or containers: Python's `str()` of them has no byte-identical form
  here, so `extract_correlation_ids` returns an error instead of a different id.
- Numbers with an exponent inside `trace`/`payload`: Python writes `1e+16`, serde writes
  `1e16`.
- Trace-filter keys outside `[A-Za-z0-9_]`: Python interpolates the key into the SQL; this
  crate refuses it.
