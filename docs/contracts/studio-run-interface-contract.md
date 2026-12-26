# Studio managed run interface, version 2

Dream Studio exposes managed runs through `ds verified-run`. A caller uses this
interface without reading Studio's SQLite database or importing its Python
modules. Dream Studio and Dream Command remain independent products. The
agent and skill catalog is optional.

## Compatibility and envelope

`capabilities` is the handshake. It returns `interface_version: 2`, provider
capabilities, and known coverage gaps. A caller requests its understood major
version with `--interface-version 2`; an unknown version is refused with exit
2 before any workspace or authority state is changed. Adding an optional
field, a provider, or a command is compatible. Renaming or removing a field,
changing its type or meaning, or making an optional input required increments
`interface_version`. Version 2 makes provider and model explicit on `start`,
requires at least one acceptance criterion, and uses JSON `null` for an absent
verdict. Human-readable output is outside the JSON compatibility guarantee.

Every `--json` command returns one object:

```json
{"interface_version":2,"command":"show","ok":true,"data":{},"error":null}
```

`data` is `null` on a refusal. `error` is `null` on success; otherwise it is an
object with a stable `code` and a human-readable `message`. A run that has not
reached a verdict has `verdict: null`. The terminal exit code is 0 for a
successful read or a passing completed run, 1 for a refused owner action or a
nonpassing run, 2 for input or version errors, and 3 for a tampered record.
`show` and `list` follow the same rule for what they read: a record that was
changed or does not match `--anchor` is exit 3 and a record that verifies but
is not shaped as Studio writes it is exit 1, each an error answer (`data` is
`null`; codes `evidence_tampered`, `record_unreadable`, `records_do_not_verify`),
never a successful read.
The JSON response still contains the run id and any recorded verdict when the
exit code is 1. Provider-reported usage is labeled as such, never billed cost.

## Decisions

1. **Capabilities.** The response lists each provider's observed and
   controlled actions separately. A missing observation or control is a
   coverage gap. The interface never claims complete action capture.
2. **Managed marker.** `marker PATH` returns `managed`, `not_managed`, or
   `unreadable`. An unreadable marker is never collapsed into `not_managed`.
   Consumers refuse their own merge when the marker says `managed` and rely on
   Studio promotion for that run.
3. **Approval.** The provider receives no owner approval key. `approve RUN
   --gate GATE` is an owner action requiring explicit confirmation, is
   idempotent for the same run, gate and tree, and refuses unknown gates. The
   provider environment marker is refused. An approval waives only a gate
   declared waivable; it cannot waive a failed check or missing isolation.
4. **Promotion.** `promote RUN` is the only supported way to move a managed
   result to its target branch. It requires explicit owner confirmation and
   rechecks the exact tree, evidence record, nonwaivable gates, budget, and
   target state. A refusal names failed or missing evidence. An exception is
   its own owner-signed record, cited by a `PASS_BY_EXCEPTION` decision; callers
   cannot set an exception flag in a promotion request.
5. **Unknown version.** Any request naming a version other than 2 returns
   `unsupported_interface_version` with exit 2. A client must not guess that
   a higher version has the same semantics.

`start` requires a nonempty request, provider, model, acceptance criteria, a
repository, and optional bounded budgets. Dream Studio chooses the run id and
the isolated workspace. `list` returns summaries; `show` returns the full
evidence view and an event cursor for following later writes. Neither creates
a verdict when none exists. The interface reports `PASS`, `FAIL`,
`UNVERIFIED`, or `PASS_BY_EXCEPTION` only when the engine recorded one.

The local authenticated HTTP projection is versioned separately at `/api/v1`.
It follows these decisions but keeps its own transport version because adding
asynchronous delivery or client scopes may evolve independently of CLI JSON.
