# Dream Studio Documentation

Dream Studio is a local-first SDLC authority and verification harness: a SQLite-backed
authority, a projection layer, work orders and gates, a verified-run harness, and thin
CLI, MCP and run-API interfaces. These docs describe that product. It does not build
skills, install adapters or inject hooks, and earlier documents that described those
things were removed rather than kept as requirements.

Private Work Orders, handoffs, raw telemetry, local audits, backups and operator decision
logs belong in local runtime state, not Git. See [Publication Boundary](PUBLICATION_BOUNDARY.md).

## Start here

- [Product Requirements](product/dream-studio-prd.md)
- [Quick Start](quickstart.md)
- [Operator Guide](operator-guide.md)
- [CLI](CLI.md)
- [Architecture](ARCHITECTURE.md)
- [Kernel and glue: which language, and why](architecture/kernel-language-split.md)
- [Database](DATABASE.md)

## Verified runs

- [Architecture](verified-runs/architecture.md)
- [User guide](verified-runs/user-guide.md)
- [Verification status](verified-runs/verification-status.md)
- [Threat and control boundary](verified-runs/threat-and-control-boundary.md)
- [Protected evidence](verified-runs/protected-evidence.md)
- [Provider capability map](verified-runs/provider-capability-map.md)

## Data architecture

- [Three-store data architecture](architecture/three-store-data-architecture.md)
- [Event store](architecture/event-store.md)
- [Event substrate](architecture/event-substrate.md)
- [Projection framework](architecture/projection-framework.md)
- [Execution telemetry spine](architecture/dream-studio-execution-telemetry-spine.md)
- [Migration authority](MIGRATION_AUTHORITY.md)

## Contracts

The [contracts](contracts/) directory holds the work-order, work-result, state, event,
projection, restore and MCP server contracts, among others. Start with the
[work-order contract](contracts/work-order-contract.md), the
[restore contract](contracts/restore-contract.md) and the
[MCP server contract](contracts/mcp-server-contract.md).

## Operations

- [Local runtime](operations/local-runtime.md)
- [Work orders](operations/work-orders.md)
- [Gates](operations/gates.md) and [local gates](contributing/local-gates.md)
- [Lint, format and docs-drift policy](operations/lint-format-baseline-policy.md)
- [Lightweight GitHub CI strategy](operations/lightweight-github-ci-strategy.md)
- [Disaster recovery](operations/disaster-recovery.md)
- [Troubleshooting](operations/troubleshooting.md)
- [Windows development commands](operations/windows-dev-commands.md)

## Reading older documents

A document that carries a "Last reviewed" date from before June 2026 describes the
platform as it was then. Where it disagrees with the code, the schema or the CLI help,
the code, the schema and the CLI win.

<!-- Last reviewed 2026-12-26 - rewritten as an index of the harness. The installed-adapter,
module-profile, skill, expert-workflow, tool-adapter and demo documents were removed with
the surfaces they described. -->
