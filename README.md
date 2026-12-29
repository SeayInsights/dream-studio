# Dream Studio

[![PR Smoke](https://github.com/SeayInsights/dream-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/SeayInsights/dream-studio/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/version-0.1.0-blue.svg)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.12-blue.svg)](pyproject.toml)

## What Dream Studio Is

**Dream Studio is a lean, local-first SDLC authority and verification harness.** It records an AI agent's
work against a local, SQLite-backed authority and checks that work with gates that run outside the
agent: task completion, defect close checks, independent review, and verified runs in an
isolated workspace. It does not inject hooks into a host tool, compile skills or agents, or
run a ceremony around the work. [`ds prove`](#prove-it) exercises two specific claims against
a throwaway project; it does not prove that every source edit is blocked.

Three parts, kept small:

- **Database and analytical projection engine** — the event store, the SQLite authority, the
  spool and projections (`core/event_store/`, `core/storage/`,
  `core/projections/`, `projections/core/`, `spool/`).
- **Verification and run harness** — work orders, gates and provider-agnostic verified runs
  (`core/work_orders/`, `core/gates/`, `core/verified_runs/`).
- **Thin interfaces** — the `ds` CLI, an MCP server (reads, and capability-gated writes) and the run API
  (`interfaces/cli/`, `integrations/mcp/`, `integrations/run_api/`).

## What it refuses to do

Two refusals, each enforced by code you can read and reproduced live by [`ds prove`](#prove-it):

- **Closing a defect whose symptom still reproduces.** A work order with an `originating_symptom`
  cannot close while that SQL check still fails — and closes once it passes.
  Enforced by [`core/work_orders/close_gates.py`](core/work_orders/close_gates.py).
- **Self-certifying its own work.** The independent-review graders that score a work order
  receive the diff but **not** the claimed task list (only the completion grader sees both), so
  a grader cannot be steered by the agent's own account of what it did.
  Enforced by [`core/work_orders/verify_main.py`](core/work_orders/verify_main.py).

## Prove it

`ds prove` stands up a disposable scratch project + authority DB, runs the two refusals
against it, prints the **real** runtime output (not a rendering of one), tears the scratch
down, and exits non-zero if any claim fails — so it doubles as a CI gate. It never touches
your live `~/.dream-studio/state/studio.db`. A representative run:

```text
ds prove — Dream Studio substrate enforcement demonstration
Scratch project + authority DB: /tmp/ds-prove-XXXXXXXX (torn down)
The operator's live ~/.dream-studio/state/studio.db is never touched.

CLAIM 1 — a defect cannot close while its symptom reproduces
  with symptom reproducing → close BLOCKED: originating_symptom: SQL-CHECK still failing
    after satisfying the symptom → close ok=True
  → PASS

CLAIM 2 — graders are blind to the claimed task list
  task list in completion prompt: True; in correctness: False; in quality: False
    diff present in all three: True
  → PASS

RESULT: 2/2 claims passed
```

`tests/integration/test_readme_prove_transcript.py` fails if this pasted transcript drifts
from what `ds prove` currently emits (a renamed claim, a `PASS` that becomes `FAIL`, a changed
count), so the README cannot quietly go stale.

## What this is not

Dream Studio is **not** a coding agent and not a model router. It does not write your code,
does not pick which model runs, does not make the model smarter, and does not replace your
host tool's skills or subagents. It is the accountability substrate *underneath* whatever
agent you already use — the system of record that agent has to answer to.

---

## Architecture Overview

```
  agent / host tool            Dream Studio
 ┌──────────────────┐   ┌─────────────────────────────────────────────┐
 │ edits, runs,     │   │  ds CLI · MCP server · run API   (interfaces)│
 │ reports          │──▶│            │                                 │
 └──────────────────┘   │  work orders · gates · verified runs         │
                        │            │                                 │
                        │  spool ──▶ event store ──▶ SQLite authority  │
                        │                         └─▶ projections      │
                        └─────────────────────────────────────────────┘
```

The authority is the source of truth. Projections and anything printed from them are derived
and can be rebuilt; a host tool's own memory is not authority. See
[docs/architecture/event-store.md](docs/architecture/event-store.md) and
[docs/verified-runs/architecture.md](docs/verified-runs/architecture.md).

---

## Quick Start

### Install Dream Studio and optional agent content

Dream Studio's Python runtime and `ds` CLI install independently of any agent or skill
catalog. The Claude Code plugin containing those cards has moved to the private
`SeayInsights/dream-agent-skills` repository. Authenticate to that repository and use
its `dream-catalog` installer or its Claude marketplace entry when you want those
skills. The catalog does not ship specialist cards. Install skills with
`dream-catalog install <claude|codex> --harness dream-studio`.

If you previously installed `dream-studio@dream-studio` as a Claude plugin, remove
that old plugin before installing the catalog plugin to avoid duplicate cards. The
Dream Studio marketplace listing is retired; Dream Studio's Python installation
continues to provide its CLI and authority database. Python 3.12+ is required.

```powershell
dream-catalog list
dream-catalog install claude --scope user --content both --dry-run
```

Studio registers no provider hooks.

### One-line install (from source)

After cloning the repo, run the install script for your platform:

**Mac/Linux:** `bash install.sh`

**Windows (PowerShell):** `.\install.ps1`

The script checks for Python 3.12+, installs it if missing, runs the Dream Studio setup, and
verifies with `ds doctor`.

### Manual install (Python 3.12+)

```powershell
git clone https://github.com/SeayInsights/dream-studio ~/builds/dream-studio
cd ~/builds/dream-studio
py -m pip install -r requirements.txt
py -m interfaces.cli.ds self-install --execute
```

`requirements.lock` pins every transitive dependency for a strictly reproducible install.

`self-install` builds the committed state of this checkout (`git archive`; it refuses a dirty
tree) into `~/.dream-studio/app/<version>-<sha>/venv`, a non-editable install that no longer
depends on the checkout. pip fetches the pinned dependencies, so the first run needs network
access or a warm pip cache. On a new home it creates the authority; on an existing one it backs
it up and migrates it with the new app before anything switches. Run it with `--dry-run`
instead of `--execute` to see every write first. Upgrade the same way after `git pull`;
`ds self-install --rollback --execute` returns to the previous app.

`self-install` writes the one launcher, `~/.dream-studio/bin/ds.cmd`, and installs the Rust
`ds-rs` binary beside it, which the launcher tries first (and falls back from, to Python, when
`ds-rs` says only Python can answer). It refuses to install without a binary: pass `--ds-rs <path>`,
`--build-ds-rs` (needs `cargo`), or `--no-ds-rs` to install without one on purpose; `INSTALL.md`
has the details. Put the launcher on PATH:

```powershell
$env:PATH = "$env:USERPROFILE\.dream-studio\bin;" + $env:PATH
```

### Health checks

```powershell
ds validate   # authority: schema version, migrations, module profiles
ds doctor     # installed runtime: app, authority, leftover Studio hooks, version
```

`ds validate` passing does not mean the install is current, and `ds doctor` passing does not
mean the schema is. Run both after `ds migrate`, a backup restore, or an upgrade.
`ds doctor --fix` retires leftover Studio hook entries from the Claude settings file it
examined, requeues failed spool events and refreshes the version marker.

### Register your first project

The `--path` flag writes a `.dream-studio-project` marker for token attribution:

```powershell
ds project register --name "My Project" --path C:\path\to\your\project
ds project set-active <project_id>
ds project next <project_id>
ds work-order start <work_order_id>
```

If you previously installed the retired Dream Studio plugin, also remove it in Claude Code with
`/plugin uninstall dream-studio@dream-studio`.

---

## CLI Reference

The full `ds` command surface — project, work order, milestone, design brief, spool, files,
verification (`ds prove`, `ds grader`, `ds verified-run`) and health checks — lives in
**[docs/CLI.md](docs/CLI.md)**.

---

## How a Build Works

```
register → set-active → next → start → [build] → task-done (×N) → close → milestone close
```

1. **Register** — `ds project register --name "My Project"` creates the project record in SQLite; create its milestones and work orders with `ds milestone create` and `ds work-order create`.
2. **Set active** — `ds project set-active <project_id>` marks this as the current project.
3. **Next** — `ds project next <project_id>` returns the first open work order.
4. **Start** — `ds work-order start <work_order_id>` stores the work-order context in the authority: its declared module boundary, open tasks and gate requirements.
5. **Build** — read the context through the work-order CLI and keep edits within the declared module boundary.
6. **Task done** — `ds work-order task-done <wo_id> <task_id>` marks each task complete; `ds work-order tasks <wo_id>` shows live status.
7. **Close** — `ds work-order close <work_order_id>` checks the gates. If they pass, the work order closes; if they fail, address the failures and retry.
8. **Milestone close** — when every work order in a milestone is complete, `ds milestone close <milestone_id>` runs the milestone verification sequence.

---

## Directory Structure

```
~/builds/dream-studio/          # SOURCE — the repo you cloned
  core/                         # event store, storage, projections, work orders, gates, verified runs, health
  interfaces/                   # the ds CLI and its commands
  integrations/                 # MCP server and run API
  projections/                  # projection read models
  spool/                        # event spool (JSONL) and ingestor
  emitters/                     # session emitters (token transcript capture)
  canonical/                    # event types, policies, the rule register
  docs/                         # contracts, schema docs, verified-run docs
  tests/                        # unit, integration and eval suites

~/.dream-studio/                # RUNTIME — local state, never committed
  state/studio.db               # SQLite authority database
  app/                          # versioned installs built by `ds self-install`
  bin/ds.cmd                    # the launcher
  backups/                      # backups taken before a migration
```

---

## Development and Testing

The unit suite is large and takes about 35 minutes on Windows. Run the file you changed, then
the gates:

```powershell
py -m pytest tests/unit/test_work_order_boundary_is_declarable.py -v
py -m core.gates.pre_push        # the repository's own quality gates
```

The full suite can be split into shards:

```powershell
$env:DREAM_STUDIO_TEST_SHARD = "1/6"
py -m pytest tests -p core.gates.shard_plugin
```

A test must give the same answer on every machine: it builds the home, git repository and
install it needs in a temporary directory. A check that is really about one machine is marked
`install_check`, is not collected by default, and runs with `py -m pytest -m install_check tests`.
See [CLAUDE.md](CLAUDE.md) for the contributor rules.

## License and Publication Boundary

Licensed under **Apache-2.0**; see [LICENSE](LICENSE). What ships is the product source, its
end-user documentation and the tests CI runs. Operator state (the SQLite authority, the
docstore, diagnostics) stays on the operator's machine under `~/.dream-studio` and is never
part of the repository.
