# Properties of the SPARK decision core

Scope: the decision core of the event validation gate (`rust/ds-events`: `validator.rs`, the
route lookup in `routes.rs`), and the C ABI layer (`capi/`) that links it into `rust/ds-kernel-spark`.
It is an optional component (`docs/architecture/kernel-language-split.md`): the default build of
the harness does not need it and does not link it.

What the core is: pure functions over plain bounded records. The I/O edge parses JSON, reads
the taxonomy, flattens the event into `Event_Gate.Event` and formats refusal texts. The core
returns a verdict (`Accepted`, `Refused` with rule codes, `Unvalidatable_Input`, `Too_Large`).

What the core is not: there is no "required keys for the event's route" rule in Python or Rust.
The required keys come from the JSON Schema (`event_id`, `event_type`, `timestamp`, `trace`,
`severity`, `payload`); `routes.json` only says where an accepted event is written. So the
required-key property below is about the schema, and the route table has its own lookup
(`Event_Routes`) with its own properties.

## The properties, in plain words

Proved by GNATprove 16.1.0 (`--level=4`, provers CVC5, Z3, Alt-Ergo, 60 s per check) from the
contracts in `src/event_gate.ads`, `src/event_text.ads` and `src/event_routes.ads`, over the
whole library project (`spark_core_lib.gpr`: the core and the ABI layer); 430 of 430 checks
discharged, 0 unproved, 0 justified, no `pragma Assume`:

1. **No run-time error, anywhere.** Every function in `src/` is proved free of index errors,
   range errors, overflow, division by zero and uninitialised reads, for every input inside the
   declared types. `Validate` has no precondition: it is total.
2. **Fail closed on size.** If the edge could not fit the event (a string over 128 bytes, an
   object over 16 keys), the verdict is `Too_Large`, never `Accepted`. A verdict nobody filled
   in defaults to `Too_Large`. (Python would accept some events this refuses, for example a
   timestamp with more than 100 fractional digits: the core is stricter, never looser.)
3. **Accepted means every rule passes.** An event is `Accepted` only if all six required keys
   are present, no key outside the nine the schema allows is present, `event_type` is in the
   allowed list, `severity` is one of the five values, and the schema, event-type format,
   trace, `event_id` and `timestamp` rules all hold. Stated exactly: the list of reasons
   returned is the set of rules that fail (`Has_Reason (R) = Fails (R)` for every rule), and
   `Accepted` is the empty list.
4. **Refusal order.** Reasons come in the order Python and Rust check them (event type, schema,
   event-type format, trace, event id, timestamp, severity), each at most once, so the first
   reason is the first failing rule.
5. **A value Python raises on is never accepted.** A truthy `event_type`, `event_id` or
   `timestamp` that is not a string is `Unvalidatable_Input` (Python raises there; the Rust
   port returns `Err`).
6. **Route lookup.** A registered type gets exactly the destinations of its first matching
   table entry. An unregistered type gets both destinations and is reported unregistered: a
   missing entry can over-record, never drop an event.
7. **Text grammars have stated shape properties**: a string accepted as an event type (minus
   one final newline) is at least 5 characters of `a-z`, `_` and `.`; an accepted UUID leaves
   at least 32 characters after trimming; an accepted ISO date (after `Z` becomes `+00:00`) is
   at least 8 characters. These are necessary conditions, not a full specification of the
   grammars; the full grammars are checked by the vectors only.

Tested only (vectors, not proved): that the rules equal Python's. The contracts prove the code
does what the rules say, not that the rules are right.

## What is deliberately not modelled

- **Refusal text.** The core returns rule codes; wording (including `Unknown event_type ...
  Valid types: [...]`) is the edge's job. The Rust parity test normalises schema wording too.
- **JSON parsing and Unicode.** The edge supplies UTF-8 bytes. The core reads bytes, as the
  Rust port reads them; non-ASCII is rejected where the Rust port rejects it.
- **Number precision.** Numbers arrive as clamped `Long_Float`; only "is it zero" and "is it
  in 0..1" are asked.
- **Nested payload content.** The schema only requires `payload` to be an object; the core
  never looks inside it. `trace` and `actor` contents are passed separately.
- **Duplicate keys, key order.** A JSON parser yields unique keys; if it did not, the core uses
  the first.
- **Where Rust returns `Err` only for message text** (a float, array or object `severity`): the
  core refuses with `Severity_Invalid`, which is Python's verdict.
- **The `format` keyword.** Python passes no format checker, so `format` is not asserted; the
  core matches.
- **`Invalid JSON Schema`.** Schema compilation is the edge's job; a schema that does not
  compile is not a case the decision core sees.
- **ISO week dates and non-ASCII separators**: refused, as in Rust (Python accepts them).

## Reading the proof

`src/event_text.ads`, `src/event_gate.ads` and `src/event_routes.ads` are the readable part:
the rules are expression functions (`Schema_Ok`, `Fails`, `Unvalidatable`) and the guarantees
are the postconditions of `Validate`, `Find`, `Lookup`. `check_no_escapes.py` rejects
`pragma Assume`, any `Annotate`, `Warnings (Off, ...)`, `SPARK_Mode => Off`, unchecked
conversions, `Suppress`, `Import`/`Export`, assertion-policy changes and blanket warning flags,
and a unit with no `SPARK_Mode` (which GNATprove would skip silently).

## Proof status (measured, GNATprove 16.1.0, `build.sh prove`, whole library project)

| Unit | Checks proved by the provers |
|---|---|
| `event_text` | 200 |
| `event_gate` | 74 |
| `event_routes` | 9 |
| `dsk_abi` (the C ABI layer) | 69 |
| Whole library | 352 by provers, plus 78 discharged by flow analysis: 430 in all, 0 unproved |

The one warning the prover prints is `attribute "Valid" is assumed to return True`, on the incoming
double in the ABI layer. It is not a `pragma Assume`; it means the refusal of NaN and infinity is
tested (a Rust test) and not proved.

No function of the core returns an unconstrained `String` (such a result lives on the Ada
secondary stack, which in the non-tasking runtime is one object for the whole process, so two
threads calling the core corrupt each other). `restrictions.adc` carries
`pragma Restrictions (No_Secondary_Stack)`, passed as `-gnatec=` to the proof and to the library
that is linked, so the compiler rejects the construct. That is what lets the Rust wrapper call
the core from any number of threads with no lock.

Manual help the prover needed: 19 loop invariants and 7 loop variants (13 and 7 in `event_text`,
5 in `event_gate`, 1 in `event_routes`), 10 `pragma Assert` (all in `Validate`), 0 ghost
code, 0 `Assume`, 0 `Annotate`. The first prover run left 10 unproved checks; three changes
cleared them: (1) preconditions say `S'Last in 0 .. Max` (a null string can have `'Last = -1`);
(2) loop variants on four `while` loops; (3) key names became named constants (`K_Event_Type`
and so on) and `Validate` evaluates each rule once into a nine-entry array. A repeated string
literal is a fresh term to the SMT solvers and made trivial conjunct elimination time out;
the constants fix that. Removing the secondary stack (the `Text`-taking rule predicates in
`event_gate.ads`) needed no further proof work: the library proved on the first run. Mutation
checks: dropping one rule from the loop in `Validate` makes the proof fail; breaking the
leap-year rule makes 1,387 of the 44,933 ISO vectors fail; `build.sh mutate` breaks the severity
rule in a copy and requires the replay to fail.

What the proof does not cover: the JSON step that builds `Event` (`convert::event_from_json` in
`rust/ds-kernel-spark/src/lib.rs`, tested against the 122 recorded events), the provers themselves (trusted), and the
rules' correctness (the vectors compare them with Python).
