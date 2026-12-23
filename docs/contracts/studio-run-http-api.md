# Verified run HTTP API, version 1

Start with `ds verified-run serve`; it binds `127.0.0.1:8774` by default.
`--host` accepts only loopback addresses or `localhost`; `--port` changes the
port. Every `/api/v1` request requires
`Authorization: Bearer TOKEN`. `ds mcp token` manages the operator token;
`ds mcp client add` issues named, revocable client tokens. The HTTP API uses
the existing Dream Studio token store, not a second credential database.
The unauthenticated `/health` endpoint reports only service health.

All `/api/v1` responses carry:

```json
{"api_version":1,"ok":true,"data":{},"error":null}
```

On a refusal, `data` is `null` and `error` contains a stable `code` and a
human-readable `message`. Unknown API versions have no route and return 404.
Adding an optional field or endpoint is compatible; removing, renaming, or
retyping a field requires `/api/v2`. The CLI's `interface_version` is
independent of this transport version.

| Method | Path | Grant | Result |
|---|---|---|---|
| GET | `/api/v1/capabilities` | `verified_run:read` | Provider observations, controls, and coverage gaps |
| GET | `/api/v1/runs` | `verified_run:read` | Up to 100 run summaries, with `verdict: null` when absent |
| GET | `/api/v1/runs/{id}?cursor=0&limit=100&anchor=...` | `verified_run:read` | Run view and evidence events, with `next_cursor`; a tampered record returns no events |
| GET | `/api/v1/marker?path=...` | `verified_run:read` | Managed marker status, including `unreadable` |
| POST | `/api/v1/runs` | `verified_run:start` | A completed run id, head anchor, view, and recorded verdict; this call waits for the bounded run |
| POST | `/api/v1/runs/{id}/approve` | `verified_run:approve` | Owner approval for one waivable gate, requiring `confirmed: true` |
| POST | `/api/v1/runs/{id}/promote` | `verified_run:promote` | Exact-tree promotion decision, requiring `confirmed: true` |

The operator root token satisfies all grants. A named client can combine read
with any other grant, but cannot combine `verified_run:start` with either
approval or promotion. This keeps a worker from approving or promoting its own
result **when the worker has only its named token**. It is a credential-scoping
rule, not a process-isolation boundary. A provider process running as the same
Windows user can potentially read the root token file or another named token.
The CLI owner guard checks an environment marker that such a process can clear;
the HTTP server sees its own environment, not the caller's. The owner functions
still require the exact run record and refuse failed or missing nonwaivable
checks, but a same-user provider can potentially call the owner endpoints for a
waivable result. Do not treat these endpoints as independent owner authority
until the provider and owner credentials have separate OS identities.

`POST /runs` requires `repo`, `request`, `provider`, `model`, and at least one
nonempty `criteria` string. Optional `checks` are objects with `id` and an
`argv` string list. The only mediated provider available today is `claude`;
Codex returns `provider_unavailable`. No run is promoted by `start`; promotion
is a separate owner call. A run without named checks can finish as
`UNVERIFIED` and cannot be promoted.

HTTP starts have conservative defaults: 3 attempts, 20,000 reported tokens,
2 USD estimated spend, 100 tool calls per attempt, 300 seconds per attempt,
and 1,200 seconds overall. Clients can lower or raise these within server
ceilings of 10 attempts, 200,000 tokens, 100 USD estimated spend, 1,000 tool
calls, 900 seconds per attempt, and 3,600 seconds overall. The USD value is
an estimate based on available provider usage and price data, not a bill.
The engine records when usage cannot be measured; the wall and attempt caps
still apply.

The API does not expose a database path or give clients authority table access.
It returns what the evidence record actually contains, including missing
verification. It does not turn recorded feature-review artifacts into verified
producer evidence; that admission gate remains closed until a separate
authority identity exists for the producer.
