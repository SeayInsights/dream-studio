# MCP Server Contract

Status: active
Command: `ds mcp serve` / `ds mcp token` / `ds mcp client add|list|revoke|rotate`
Engine: `integrations.mcp` (`server.py` protocol handler, `app.py` Streamable HTTP
transport, `tools.py` tool registry, `auth.py` root token + named clients)

## Purpose

Exposes a curated slice of Dream Studio's SQLite authority (reads, plus the writes in
"Capability-gated tools" below) as an MCP
(Model Context Protocol) server, so a network client — Fulcrum, an MCP gateway, or
any other MCP-speaking tool — can read project, work-order, review, skill, memory,
and health state without shelling out to the `ds` CLI or touching SQLite directly.

This fills the `mcp` slot `adapter-projections/mcp/server-policy.json` already
declared (`adapter_role: projection`, `authority.source: dream_studio_sqlite`) but
that, before this, had no runtime behind it.

## Why curated, not the whole CLI

`ds` commands assume an operator at a terminal as their own confirmation step —
`uninstall --purge-state`, migration execution, `review --record`, anything that
mutates SQLite authority or the filesystem. An MCP client calling this server over
the network is not a watched terminal, so the registry (`integrations/mcp/tools.py`)
is curated rather than a mirror of the CLI: eleven read tools (project, work-order,
review, skill, memory, and health state, and the non-executing close-gate preview) and
twelve mutating tools, each behind a named capability (see "Capability-gated tools"
below). See that module's own docstring for the reasoning. Each mutating tool has a test that an identity without
its capability is refused (`tests/unit/integrations/test_mcp_server.py`,
`test_*_denies_an_identity_without_the_capability`); that, not a read-only registry,
is the standing guard against a write path slipping in unreviewed, and it is not a
substitute for reading the registry before adding to it.

The close-gate preview (`core.work_orders.close_main.check_close_gates`) is deliberately
**not** a read tool, although it is documented as non-mutating. "Does not mutate" there
means it does not change the work order's status; the preview still executes the work
order's `TEST-CHECK` commands as subprocesses in the project's repository (it also runs
`git rev-parse HEAD`), sends an in-process request, with any HTTP method, to the
projections API app for each `API-CHECK`, and emits a `validation.result_recorded` event
to the spool for each check it ran. A tool with no `required_capability` is open to a
read-only client, so exposing it would let that client run commands and write events.
It becomes a read tool only once it has a mode that evaluates the gates without running
checks (and states, per gate, that it did not run).

A tool is *allowed* to mutate authority state, but only by declaring a
`required_capability` from `auth.KNOWN_CAPABILITIES` and passing the same deliberate
review every tool here already gets. Declaring a capability is necessary for a
mutating tool to exist at all; it is never sufficient on its own for one to be added.

### `ds_gate_check`: the close-gate preview, without executing

`ds_gate_check` is a read tool (no capability). It calls
`core.work_orders.close_main.check_close_gates(run_checks=False)` and nothing else; a test
parses `integrations/mcp/` and fails if any `check_close_gates` call there does not pass
`run_checks=False` literally, or if any module there names a function that executes
(`run_gate_check`, `_run_ac_gate`, `run_executable_checks`, `closability`, and the rest of
the list in the test), however it is imported, aliased or looked up by string.

The executing form is not exposed, and not behind a capability either: it stays CLI-only.
`check_close_gates` is documented as non-mutating, which means only that it leaves the work
order's status alone. Called with its default (`run_checks=True`) it executes. It runs each
`TEST-CHECK` as a subprocess in the project's repository, sends an in-process request, with
any HTTP method, to the projections API app for each `API-CHECK`, runs `git log` in the
project's repository to compare a stored artifact's commit for the four artifact-backed
gates (`api_contract_exists`, `design_critique`, `security_scan`, `independent_review`), and
writes a `validation.result_recorded` event to the spool for every check it executed,
`SQL-CHECK` included. A tool with no `required_capability` is open to a read-only client,
so exposing that would let the client run commands and write events.

The non-executing form starts no subprocess, makes no request and writes no event, and it
opens the authority read-only: the connection it holds is `mode=ro`, and the readers it calls
(artifact, runtime-state, carry-over; they open `mode=rw` by default and only SELECT) run
under `core.config.database.read_only_authority()`, which forces every `connect_existing`
read-only, so a write through any of them fails with "readonly database". A test asserts each
of these, with every way out of the process patched to raise and a spy on every `sqlite3`
open of the authority, and a mutation check reintroduces one at a time.

It evaluates what can be read: the artifact-backed gates' presence, envelope and content
checks (from the authority), the gates that read only authority rows (`design_brief_locked`,
`api_contract_and_security_review`), `change_impact_affirmed`, the structural invariants and
the phase. Each gate comes back as one of three states:

- `pass`: every part of the gate was evaluated and none objected.
- `fail`: something that needed no execution objected (an artifact the authority holds that
  is blocked or failed, an unrecognised check kind, no `TEST-CHECK` registered for
  `all_tests_pass`). An artifact the authority does not hold is `not_run`, not `fail`, because
  the file may exist on disk where this process cannot look.
- `not_run`: a part of the gate was not evaluated, and the record says which. A definite
  `fail` outranks `not_run` within a gate; `not_run` is never reported as `pass`.

What is `not_run`, and why:

- Every acceptance criterion that is a check: `TEST-CHECK` (a subprocess), `API-CHECK` (a
  request), and also `SQL-CHECK`. A `SQL-CHECK` starts nothing, but its query is written by
  whoever held `work_order:add_task`, and this tool is open to clients holding no
  capability. Evaluating it, even `mode=ro`, would let any client learn one bit per call
  about any table in the authority, past the curated read tools, using a query it did not
  write and could not otherwise run. So the preview never hands authored SQL to sqlite.
- The stored-commit comparison behind the artifact gates (`git log`).
- Every gate that reads a file from `.planning` on disk: `spec_approved`,
  `design_critique`, `game_validate`, `anti_slop_passed`, `independent_review_passed`, and
  the on-disk fallback of the artifact gates (an artifact the authority does not hold).
  The `ds` CLI reads its working directory's `.planning`. This server has no project
  directory, and reading the code root's `.planning` or the server's working directory would
  report "not found", a `fail`, for work orders that pass with the right directory. The
  project's recorded path is not used either: `project:create` lets a client record any path,
  so reading it would make the preview a file-existence oracle for the server's disk. An
  artifact that the authority does hold is judged as usual.

The result adds `checks_run: false`, `gates` (per gate: `status`, `failures`, `not_run`),
`gates_not_run`, `overall` (`fail`, else `not_run`, else `pass`), and keeps `gate_failures`
(definite failures only) and `gates_pass`, which is true only when `overall` is `pass`.

A `not_run` that matters is visible, not buried: `gates_not_run` lists the gates, each
gate's `not_run` carries the reason, and a client that wants the result with the checks and
the disk gates evaluated runs the CLI from the project.

It is not a closability verdict, in either form. `close_work_order` also enforces gates the
preview does not evaluate: `tasks_done`, the originating-symptom re-run, the default-on
`independent_review` for work-order types whose post-gate does not name it, `lane_review`,
`dashboard_truth`, and a green `main`. `overall: "pass"` means nothing previewed objects.

## Root token vs. named clients

Two distinct kinds of caller authenticate against this server:

- **The root token** (`ds mcp token`) is the operator's own machine-local secret,
  unrestricted — the same "operator at a terminal" trust `ds` has always assumed,
  just reachable over the network too. It satisfies every capability check,
  including one no tool declares yet.
- **A named client** (`ds mcp client add <name> --capabilities ...`) is a specific,
  nameable, revocable caller — Fulcrum, a gateway, an individual agent — limited to
  exactly the capabilities it was issued. Its token is generated once, shown once,
  and only its sha256 hash is ever persisted (`~/.dream-studio/state/mcp-token.json`,
  alongside the root token), the same "generate, hash, hand back the plaintext
  exactly once" shape `core.work_orders.review_answers.record_dispatch` already uses
  for a review lane's per-reviewer credentials.

A tool with `required_capability=None` (the read-only tools) is reachable by the root
token **or any authenticated named client**, including a read-only client with no
capability at all: capabilities only ever gate a tool that declares one, they never
narrow what is already open. The root token satisfies every capability.

### Capability-gated tools

Each of these writes to the authority and is refused to a named client that does not
hold its capability:

| Tool | Capability |
| --- | --- |
| `ds_project_create` | `project:create` |
| `ds_milestone_create` | `milestone:create` |
| `ds_work_order_create` | `work_order:create` |
| `ds_work_order_add_task` | `work_order:add_task` |
| `ds_work_order_start` | `work_order:start` |
| `ds_work_order_task_start` | `work_order:task_mutate` |
| `ds_work_order_task_done` | `work_order:task_mutate` |
| `ds_work_order_advance` | `work_order:advance` |
| `ds_work_order_close` | `work_order:close` |
| `ds_work_order_board_mutate` | `work_order:board_change` |
| `ds_review_dispatch` | `review:dispatch` |
| `ds_review_run` | `review:run` |
| `ds_review_record` | `review:record` |

**`review:dispatch` and `review:record` can never be granted to the same client.**
`record_dispatch()` mints every reviewer's credential in one call and returns all of
them, in plaintext, to whoever calls dispatch — that is the round table's chair. A
client that could also call `record` (spend a specific reviewer's credential) would
be, in one identity, simultaneously the chair and every reviewer — exactly what
`record_dispatch()`'s own credential scheme exists to make impossible ("a local tool
without an identity system cannot prove the chair did not answer as a seat"). This is
enforced in code (`auth.add_client` raises), not merely documented. It closes the
single-identity case specifically; it cannot and does not stop one human operator
holding two separate client tokens from manually relaying a credential between them —
no local, identity-less tool can. `review:run` is not part of this rule: it consumes
no reviewer credential (`ds review --run` only requires that a dispatch exists for
the work order), and the recording door re-executes any claimed reproduction
independently regardless of who submitted it — but it is still, on its own,
an uncredentialed "run a command in a fresh container for any dispatched work order"
capability, worth scoping deliberately on its own terms.

`tools/list` is **not** filtered by capability — every authenticated caller, root or
named, sees the full registry (names, descriptions, schemas), including any tool it
cannot actually call. Enforcement happens only at `tools/call` time, with a clear
`forbidden: missing capability <name>` error rather than folding a permission
question into "unknown tool."

## Transport

Streamable HTTP (one endpoint, `POST /mcp`), matching the current MCP spec's
recommended transport for a network-reachable server. No SSE server-push stream is
implemented — every tool here is a single request/response read, so there is nothing
for the server to push. `GET /health` is unauthenticated, matching the dashboard
API's own `/api/health`; every other request on this server requires auth.

## Auth

Every `/mcp` request requires `Authorization: Bearer <token>`, checked against the
root token first and then every named client (`integrations/mcp/auth.py::authenticate`).
The root token is generated on first use (`ds mcp token`, or automatically on first
`ds mcp serve`) and stored at `~/.dream-studio/state/mcp-token.json` (`0o600` where
the platform supports it), alongside a `clients` map of every named client's sha256
token hash and capabilities — never the plaintext. `ds mcp token --rotate` invalidates
the old root token immediately without touching any provisioned client; `ds mcp client
rotate <name>` does the same for one client without touching the root token or any
other client. Neither the root token nor a client's token is ever returned by any tool
call or logged; only `ds mcp token` and `ds mcp client add|rotate`'s own stdout carry a
plaintext token, on the operator's own terminal, once, at issuance.

## Starting it

```
ds mcp serve                      # http://127.0.0.1:8788/mcp
ds mcp serve --port 9000          # any other free port
```

The default port is 8788. It was 8765 until 2026-10, a port other local MCP tooling
commonly uses, so on a machine running both whichever started second failed to bind.
The server runs in the foreground until stopped; run it from the installed app's
launcher (`<home>/bin/ds.cmd mcp serve`, written by `ds self-install`) so it serves the
installed code, not a checkout.

## Connecting a client

A client that is not the operator's own terminal (a gateway, an agent, another tool)
gets its own named, scoped credential, never the root token:

```
ds mcp client add <name> --capabilities <only what it calls>
```

The token is printed once. Read-only tools need no capability: a client that only
reads is added with `ds mcp client add <name> --read-only`. Otherwise grant the smallest
capability set its calls require, and never `review:dispatch` together with
`review:record` (`auth.add_client` refuses that pair). A refused `client add`, `revoke`
or `rotate` exits 1. `ds mcp client revoke <name>`
ends one client's access without touching any other.

## Network exposure

`ds mcp serve` binds `127.0.0.1` by default, which every process on the same machine
can reach. Passing `--host 0.0.0.0` is needed only for a client on another machine; it
exposes the server to the network and prints an explicit warning on start. Binding beyond
localhost does not relax auth — every `/mcp` call still requires the bearer token
regardless of bind address.

## The server's home is the only home

`ds mcp serve` is started against one Dream Studio home (its global `--home`, else
`DREAM_STUDIO_HOME`, else the user's default), and `build_app(dream_studio_home=...)` binds that
home once. Every tool call reads and writes that home, and no other. A capability scopes what a
client may do; it never scopes, or lets a client choose, which authority it does it against.

The binding is structural, not a filter. A handler is `handler(ctx, /, **arguments)`: `ctx` is a
`CallContext` the server builds from its own home and the caller's authenticated identity, and
the keyword parameters are exactly the properties of the tool's advertised `inputSchema`. There
is no handler parameter a client's arguments could fill with a home, a root, a path to a
database or an identity. Before 2026-10 handlers took `dream_studio_home` as a parameter and
`tools/call` merged the client's arguments over the server's value, so any authenticated client,
a read-only one included, could point a read tool at another home on the server's disk, and a
client holding a mutating capability could write to one (#903).

### Arguments are validated against the advertised schema

`tools/call` validates `arguments` against the tool's `inputSchema` before the handler runs, and
a call that does not conform is refused with JSON-RPC error `-32602` (invalid params) and no
effect:

- every object in the schema, nested ones included, is closed (`additionalProperties: false`):
  an argument the schema does not name is refused, whatever it is called;
- `required` properties must be present, and each value must have the declared `type` (`integer`
  means a JSON integer: not a boolean, not `1.0`), `enum` and array `items`;
- `arguments` must be an object when present (`null` and absent both mean none);
- the capability check runs first, so a client without the capability gets `-32001` and learns
  nothing from the shape of the argument errors;
- the message names each problem (at most five) and echoes a client's own value only where a
  type or enum mismatch does; it never carries data read from the authority.

`params` keys other than `name` and `arguments` (`_meta`, or a stray `dream_studio_home`) are
never read.

A standing test (`tests/unit/integrations/test_mcp_tool_arguments_guard.py`) fails when a tool's
schema names an authority-selecting argument (an explicit deny-list, plus any path-shaped name
nobody has accepted as data), when a handler takes `**kwargs` or any parameter its schema does not
advertise, or when an object in a schema is open. `tests/unit/integrations/
test_mcp_home_is_the_servers.py` calls every tool with a client-supplied `dream_studio_home`, as a
read-only client and as the root token, and checks that both homes' databases are unchanged.

### Argument classes

Every tool argument is one of three kinds. Only the third would redirect a call, and none is
exposed.

| Class | What it is | Examples |
| --- | --- | --- |
| identifier | names a row in the bound home's authority; an id that names nothing is an error from the database lookup | `project_id`, `milestone_id`, `work_order_id`, `task_id`, `reviewer` |
| data | a value recorded or interpreted, never a place the server is pointed at | `name`, `title`, `description`, `status_filter`, `priority`, `to`, `note`, `text`, `category`, `tags`, `limit`, `pack_filter`, flags (`accept_no_brief`, `in_sequence`, `force_new_round`), `accept_structure`, `originating_symptom`, `acceptance_criteria`, `why`, `module_boundary`, `credential`, `command`, `answers`, `order_index`, `work_order_type` |
| authority selector | picks which home, root, database, directory or caller a call acts on | `dream_studio_home`, `source_root`, `db_path`, `planning_root`, `identity`, `actor`, `run_checks`, `force`, `skip_verify` (none is a tool argument) |

Two data arguments name a path or are read as one, and are accepted deliberately:

- `ds_project_create.project_path` is a path on the server's machine that the project row records.
  When given, the server also writes a `.dream-studio-project` marker in it (and runs `git config`
  there), which is what the tool's description says. It does not select the authority.
- `ds_work_order_add_task` hands `title`, `description` and `acceptance_criteria` to the round
  table's admission, which keeps a path-shaped token in the text only when it names a file that
  exists under the server's code root.

Neither selects an authority, but both make the server touch a client-chosen path, which is the
file-existence-oracle shape `ds_gate_check` avoids (see above). They are recorded here so that
widening either is a reviewed change, not a drift.

## Invariants

1. A tool with `required_capability=None` is read-only, reachable by any
   authenticated identity. A tool that mutates authority state MUST declare a
   capability from `auth.KNOWN_CAPABILITIES` — and still requires the same
   deliberate review every tool here gets before it joins the registry; declaring a
   capability is necessary, never sufficient.
2. A tool handler's exception is reported as an `isError` tool result, never allowed
   to raise out of the JSON-RPC layer — a network client cannot see a Python
   traceback, and the RPC layer must not crash the process on a bad call.
3. Neither the root token nor a client's token is ever included in a tool result, a
   log line, or an error message.
4. `/mcp` refuses every request without a valid bearer token (root or a named
   client) except `GET /health`.
5. Tool handlers call the same `core.*` pure functions the CLI itself calls — no
   `subprocess.run(["ds", ...])` — so this server and the CLI never drift into two
   different ways of answering the same question.
6. A single client is never granted both `review:dispatch` and `review:record` —
   enforced in `auth.add_client`, not just documented.
7. The server binds its Dream Studio home once, at start, and every tool call uses that home
   and no other. No tool argument selects a home, a root, a database, a directory to read or an
   identity: a handler takes `(ctx, /, **arguments)` with `ctx` built by the server, and its
   keyword parameters are exactly its advertised schema's properties. Enforced by
   `tests/unit/integrations/test_mcp_tool_arguments_guard.py` and
   `tests/unit/integrations/test_mcp_home_is_the_servers.py`.
8. An argument the advertised `inputSchema` does not name, at any depth, is refused with
   `-32602` and has no effect; so is a wrong type, a missing required argument, and a value
   outside an enum. Nothing a client sends reaches a handler except through the schema.
