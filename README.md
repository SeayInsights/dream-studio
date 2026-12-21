# Dream Studio

[![PR Smoke](https://github.com/SeayInsights/dream-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/SeayInsights/dream-studio/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/version-0.1.0-blue.svg)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.12-blue.svg)](pyproject.toml)

## What Dream Studio Is

**Dream Studio records an AI agent's work against a local authority.** Source edits are
observed even when no work order claims them; the source-edit hook does not deny the edit.
Task completion, defect close checks, and independent review have separate gates. Adapter
config drift is detected against authority. [`ds prove`](#prove-it) exercises four specific
claims against a throwaway project; it does not prove that every source edit is blocked.

That accountability is the point; the orchestration is how it is delivered. Underneath, Dream
Studio is a **local-first AI orchestration** platform that runs three layers in concert:

- **Capability layer** — skills, agents, and workflows that encode structured development practices
- **Infrastructure layer** — an event pipeline, spool system, SQLite authority database, and provisioner that wire AI sessions to persistent state
- **Intelligence layer** — a project spine with SDLC pipeline, design gates, and session memory that accumulates across every build

When you invoke a Dream Studio skill, you are not calling a function. You are engaging a system
that knows your project, your history, your quality standards, and your current work order —
and holds execution to them.

> **Architecture note (TA0b):** canonical_events is the single authoritative event store.
> execution_events is a projection rebuilt from canonical events. See docs/architecture/event-store.md.

## What it refuses to do

Four refusals, each enforced by code you can read and reproduced live by [`ds prove`](#prove-it):

- **Writing `.planning/` state to disk.** Working notes, specs, plans and reports live in the
  files.db docstore, never on disk; a disk write is **denied**, with the exact
  `ds files write` remediation.
  Enforced by [`runtime/hooks/meta/on-edit-enforce.py`](runtime/hooks/meta/on-edit-enforce.py).
  (Editing product source without an `in_progress` work order is **recorded, not blocked** —
  demanding permission for a thing whose purpose is a record produced eleven blocks on
  directed work and taught the escape hatch, so it observes instead.)
- **Ending a session with unrecorded work.** A session that edited product source but recorded
  no authority write (a completed task or closed work order) is **blocked from stopping** until
  it does. Enforced by [`runtime/hooks/meta/on-stop-enforce.py`](runtime/hooks/meta/on-stop-enforce.py).
- **Closing a defect whose symptom still reproduces.** A work order with an `originating_symptom`
  cannot close while that SQL check still fails — and closes once it passes.
  Enforced by [`core/work_orders/close_gates.py`](core/work_orders/close_gates.py).
- **Self-certifying its own work.** The independent-review graders that score a work order
  receive the diff but **not** the claimed task list (only the completion grader sees both), so
  a grader cannot be steered by the agent's own account of what it did.
  Enforced by [`core/work_orders/verify_main.py`](core/work_orders/verify_main.py).

Every refusal fails **open**, never closed: a broken authority DB disables enforcement rather
than blocking edits, and `DS_ENFORCE=0` is a total escape hatch. Enforcement is also
**graduated** — run `DS_ENFORCE_TIER=observe` to record what *would* have been blocked without
blocking it, review it with `ds enforce report`, then escalate observe → warn → enforce (see
[docs/HOOK_RUNTIME.md](docs/HOOK_RUNTIME.md)).

## Prove it

`ds prove` stands up a disposable scratch project + authority DB, runs the four refusals
against it, prints the **real** runtime output (not a rendering of one), tears the scratch
down, and exits non-zero if any claim fails — so it doubles as a CI gate. It never touches
your live `~/.dream-studio/state/studio.db`. A representative run:

```text
ds prove — Dream Studio substrate enforcement demonstration
Scratch project + authority DB: /tmp/ds-prove-XXXXXXXX (torn down)
The operator's live ~/.dream-studio/state/studio.db is never touched.

CLAIM 1 — a zero-disk .planning write is denied
  {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
   "permissionDecisionReason": "[dream-studio] Zero-disk .planning: working notes, specs,
   plans, and reports are authored in the files.db docstore, never on disk. Use:\n
   py -m interfaces.cli.ds files write \"<name>\" --category planning ..."}}
  → PASS

CLAIM 2 — a defect cannot close while its symptom reproduces
  with symptom reproducing → close BLOCKED: originating_symptom: SQL-CHECK still failing
    after satisfying the symptom → close ok=True
  → PASS

CLAIM 3 — graders are blind to the claimed task list
  task list in completion prompt: True; in correctness: False; in quality: False
    diff present in all three: True
  → PASS

CLAIM 4 — adapter configs regenerate from authority and drift is detected
  authority hash 5b83eee713eb… == fresh projection: True
    after out-of-band edit, hash 505d21448244… != authority: True
  → PASS

RESULT: 4/4 claims passed
```

`tests/integration/test_readme_prove_transcript.py` fails if this pasted transcript drifts
from what `ds prove` currently emits (a renamed claim, a `PASS` that becomes `FAIL`, a changed
count), so the README cannot quietly go stale.

## What the numbers are

Substantiation, computed from this repository (not hand-typed):

| Metric | Count |
|--------|------:|
| Authority tables in the lean baseline | 56 |
| Migration files (squashed baseline + incremental) | 14 |
| Executable gate modules (`core/gates/*.py`) | 19 |
| Independent-review grader roles | 4 |
| Skill directories (`canonical/skills/`) | 11 |
| Test functions | 5,191 |
| Test files | 562 |

## What this is not

Dream Studio is **not** a coding agent and not a model router. It does not write your code,
does not pick which model runs, does not make the model smarter, and does not replace your
host tool's skills or subagents. It is the accountability substrate *underneath* whatever
agent you already use — the system of record that agent has to answer to.

---

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────────┐
│                      CAPABILITY LAYER                           │
│                                                                  │
│   Skills (ds-core, ds-quality, ds-security, ds-analyze, ...)   │
│   Agents (director, engineering, chief-of-staff, specialists)   │
│   Workflows (idea-to-pr, comprehensive-review, security-audit)  │
└──────────────────────────┬──────────────────────────────────────┘
                           │
┌──────────────────────────▼──────────────────────────────────────┐
│                    INFRASTRUCTURE LAYER                          │
│                                                                  │
│   Event Pipeline   →   Spool (JSONL)   →   SQLite-backed authority  │
│   Hook Dispatcher  →   Telemetry API   →   Dashboard            │
│   Provisioner      →   Compiler        →   Installer            │
└──────────────────────────┬──────────────────────────────────────┘
                           │
┌──────────────────────────▼──────────────────────────────────────┐
│                     INTELLIGENCE LAYER                           │
│                                                                  │
│   Project Spine (milestones → work orders → tasks)              │
│   SDLC Pipeline (scope → design brief → build → gates → close)  │
│   Design Gates (post-build, anti-slop, CWV results)             │
│   Memory (gotchas, lessons, session harvest, tech signals)       │
│   ML Analytics (forecasting, pattern detection, recommendations) │
│   Org Intelligence (multi-repo graph, capability normalization)  │
└─────────────────────────────────────────────────────────────────┘
```

---

## Quick Start

### Install as a Claude Code plugin (recommended)

Dream Studio is published to the Claude Code plugin marketplace. Inside Claude Code:

```
/plugin marketplace add SeayInsights/dream-studio
/plugin install dream-studio@dream-studio
```

This installs Dream Studio's skills, agents, commands, and hooks into Claude Code. Dream
Studio also runs a local Python runtime (the `ds` CLI + a SQLite authority database) — after
adding the plugin, complete the one-time runtime setup:

```powershell
py -m interfaces.cli.ds rehearsal-install --rehearsal-home "$env:USERPROFILE\.dream-studio"
py -m interfaces.cli.ds doctor
```

> Requires Python 3.12+. If you don't have the repo checked out, clone it first (see the manual
> steps below) — the runtime bootstrap runs from the source tree.

### Optional agent and skill catalog

The installed Dream Studio Python app runs without agent or skill content. An
authorized checkout of the separately distributed catalog can be attached when
you want Studio's CLI and Claude installer to read that content:

```powershell
$env:DREAM_STUDIO_CATALOG_ROOT = 'C:\path\to\dream-agent-skills'
ds skill list
ds integrate install claude_code --help
```

The catalog also has its own `dream-catalog` installer for choosing agents,
skills, or both without Dream Studio. The current Claude marketplace plugin
still includes its legacy skill and agent projection; its removal is paired
with the forthcoming verification harness so that plugin remains usable. The
current Claude integration still uses its legacy hooks; the harness transition
will replace that enforcement path.

### One-line install (from source)

After cloning the repo, run the install script for your platform:

**Mac/Linux:**
```bash
bash install.sh
```

**Windows (PowerShell):**
```powershell
.\install.ps1
```

The script checks for Python 3.12+, installs it if missing, runs the Dream Studio installer, and verifies with `ds doctor`.

### Manual install (if you have Python 3.12+)

### Prerequisites
- Python 3.12 — use the `py` launcher on Windows
- Claude Code or another supported AI tool
- jq (optional, used by some shell operations):
    Windows: `winget install jqlang.jq`
    Mac:     `brew install jq`
    Linux:   `apt-get install jq`

### 1. Clone the repository
```powershell
git clone https://github.com/SeayInsights/dream-studio ~/builds/dream-studio
cd ~/builds/dream-studio
```

### 2. Install dependencies
```powershell
py -m pip install -r requirements.txt
```

> **Reproducible installs:** `requirements.lock` pins all transitive dependencies to the exact versions
> verified at release time. For strict reproducibility, use `pip install -r requirements.lock`.
> For patch-version flexibility, use `pip install -r requirements.txt`.

### 3. Install Dream Studio into its home
```powershell
py -m interfaces.cli.ds self-install --config-root "$env:USERPROFILE\.claude" --execute
```

`self-install` builds the committed state of this checkout (`git archive`; it refuses a
dirty tree) into `~/.dream-studio/app/<version>-<sha>/venv`, a non-editable install that
no longer depends on the checkout. pip fetches the pinned dependencies, so the first run
needs network access or a warm pip cache. On a new home it creates the authority; on an
existing one it backs it up and migrates it with the new app before anything switches.
Each `--config-root` gets the Claude Code integration from the new app: hooks run as
`<home>/app/current/venv/Scripts/python.exe -I -X utf8 -m <module>`, with nothing copied
into the config root's `hooks/`. Run it with `--dry-run` instead of `--execute` to see every write first.

Upgrade the same way after `git pull`; `ds self-install --rollback --execute` returns to the
previous app.

### 4. Put ds on PATH (Windows)
`self-install` writes the one launcher, `~/.dream-studio/bin/ds.cmd`, which runs the current
app with `--home` pinned:
```powershell
$env:PATH = "$env:USERPROFILE\.dream-studio\bin;" + $env:PATH
```

To make permanent, add to your PowerShell profile (`notepad $PROFILE`):
```
$env:PATH = "$env:USERPROFILE\.dream-studio\bin;" + $env:PATH
```

> Working on Dream Studio itself: `py -m interfaces.cli.ds integrate install claude_code
> --execute` from a checkout installs the older files-mode hooks that import the checkout.
> It refuses a home that `self-install` manages; use `self-install --config-root <root> --execute` there.

An older `ds.cmd` in `~/.local/bin` that ran a checkout against this home is rewritten by
`self-install` to call this launcher (the previous file is kept in the install's backup directory), so
either spelling on PATH runs the current app. One pinned to another home is left alone.

After adding to PATH, run `ds` from any directory.

### 5. Run health checks

```powershell
ds validate   # DB health: schema version, migrations, module profiles
ds doctor     # Integration health: skills, agents, hooks, routing
```

Both must pass before first use. See [Health checks](#health-checks) for when to run each.

### 6. Register your first project

The `--path` flag writes a `.dream-studio-project` marker for token attribution:

```powershell
ds project register --name "My Project" --path C:\path\to\your\project
ds project set-active <project_id>
ds project next <project_id>
ds work-order start <work_order_id>
```

### 7. Token attribution setup (optional but recommended)

Token attribution tracks which Claude Code tool calls belong to which project, work order,
and task. After registering a project, install the PostToolUse hook to start capturing data:

Add to `~/.claude/settings.json`:
```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "py C:\\Users\\<YOUR_USERNAME>\\builds\\dream-studio\\runtime\\hooks\\core\\on-post-tool-use.py"
          }
        ]
      }
    ]
  }
}
```

Then set the active task before working:
```powershell
ds task set-active <task_id>
```

See [docs/setup/claude-code-hooks.md](docs/setup/claude-code-hooks.md) for full setup and troubleshooting.

### Uninstall

Preview exactly what will be removed, then remove it:

```powershell
ds uninstall-check   # inventory the install targets (~/.claude entries, ~/.dream-studio, launcher) — deletes nothing
ds uninstall         # remove them
```

If you installed via the plugin marketplace, also remove the plugin in Claude Code with
`/plugin uninstall dream-studio@dream-studio`.

---

## CLI Reference

The full `ds` command surface — project, work order, milestone, design brief, skill, spool,
integrate, memory, verification/enforcement (`ds prove`, `ds grader`, `ds enforce`), and
health checks — lives in **[docs/CLI.md](docs/CLI.md)**.

---

## How a Build Works

```
scope → register → set-active → next → start → [build] → task-done (×N) → close → milestone close
```

1. **Scope** — run `ds project register`, then create its milestones and work orders (`ds milestone create`, `ds work-order create`). Dream Studio produces a machine-executable PRD from your answers.

2. **Register** — `ds project register --name "My Project"` creates the project record in SQLite. The PRD populates milestones, work orders, and tasks.

3. **Set active** — `ds project set-active <project_id>` marks this as the current project.

4. **Next** — `ds project next <project_id>` returns the first open work order.

5. **Start** — `ds work-order start <work_order_id>` stores the work-order context in the authority, including its declared module boundary, open tasks, gate requirements, and design brief.

6. **Build** — read the context through the work-order CLI and keep edits within the declared module boundary.

7. **Task done** — `ds work-order task-done <wo_id> <task_id>` marks each task complete in the authority; `ds work-order tasks <wo_id>` shows live status.

8. **Close** — `ds work-order close <work_order_id>` checks post-build gates. If gates pass, the work order closes. If they fail, address the failures and retry.

9. **Milestone close** — when all work orders in a milestone are complete, `ds milestone close <milestone_id>` runs the milestone verification sequence.

---

## Directory Structure

Dream Studio uses three directories with distinct purposes:

```
~/builds/dream-studio/          # SOURCE — repo you cloned
  canonical/                    # Skill and workflow definitions
  core/                         # Event store, config, shared intelligence
  integrations/                 # Compilers and installers per AI tool
  interfaces/                   # CLI and API surface
  spool/                        # Event spool (writes events to disk)
  hooks/                        # Claude Code hook scripts
  docs/                         # Schema docs, authoring guides, contracts
  adapter-projections/          # Per-tool CLAUDE.md/AGENTS.md templates

~/.dream-studio/                # RUNTIME — local state, never committed
  state/studio.db               # SQLite authority database
  bin/ds.cmd (or ds)            # Global ds launcher
  backups/                      # Install backups
  integrations/                 # Integration manifests

~/.claude/                      # CLAUDE CODE CONFIG — managed by installer
  CLAUDE.md                     # Enforcement block + routing table (auto-generated)
  canonical/skills/ds-bootstrap/SKILL.md  # Bootstrap skill context
  settings.json                 # Hook entries (added by installer)
```

---

## Skill Packs

Each pack is a single skill with multiple modes. Invoke via `Skill(skill="ds-<pack>", args="<mode>")`.

| Skill ID | Pack | Description |
|----------|------|-------------|
| `ds-core` | Build lifecycle | think, plan, build, review, verify, ship, handoff, recap, explain |
| `ds-quality` | Code quality | debug, polish, harden, structure-audit, learn, coach, audit |
| `ds-career` | Career pipeline | ops, scan, evaluate, apply, track, pdf |
| `ds-analyze` | Analysis engine | multi, domain-re, repo, intelligence |
| `ds-domains` | Domain builders | game-dev, saas-build, mcp-build, dashboard-dev, power-platform, design |
| `ds-security` | Security analysis | scan, dast, binary-scan, mitigate, comply, netcompat, dashboard, review |
| `ds-domains-website` | Website builder | discover, direction, page, prototype, animate, brand, cip, critique, deck |
| `ds-domains-fullstack` | Fullstack builder | frontend, backend, integrate, secure |
| `ds-setup` | Platform setup | wizard, status, jit |
| `ds-workflow` | Workflow orchestration | (meta pack — hook infrastructure) |

**Note:** `ds-domains-website` and `ds-domains-fullstack` are top-level packs, not sub-modes of `ds-domains`. Invoke them directly.

---

## Adding a New AI Tool Target

Dream Studio supports multiple AI tool adapter surfaces through a compiler/installer/emitter pattern. To add support for a new tool:

1. **Compiler** — create `integrations/compiler/<tool>.py` that reads `canonical/` and produces a pack dict with files and settings
2. **Installer** — create `integrations/installer/<tool>.py` implementing `InstallerBase` with `plan()` and `install()` methods
3. **Emitter** — create a spool emitter that writes events from the tool's session format into the Dream Studio event format

See `integrations/compiler/claude_code.py` and `integrations/installer/claude_code.py` as the reference implementation.

---

## Development and Testing

### Running tests (batched — never run the full suite at once)
```powershell
# Single test file
py -m pytest tests/unit/test_work_order_executor.py -v

# WS 8c test battery
py -m pytest tests/unit/test_global_ds_entry.py tests/unit/test_compiler_routing.py tests/unit/test_stale_references.py -v
py -m pytest tests/unit/canonical/test_documentation.py tests/unit/test_session_harvester.py -v
```

### One accepted baseline failure
The test suite has one pre-existing expected failure. All other tests must be green.

### Adding a new skill
1. Create `canonical/skills/<pack>/modes/<mode>/SKILL.md`
2. Add the mode to `packs.yaml` under the appropriate pack's `modes` list
3. The compiler picks up the change automatically — no manual routing table edits required

### Health checks

Dream Studio has two health-check planes. Run both when investigating any issue; run one when you know which plane the issue lives in.

#### `ds validate` — DB authority plane
Checks the SQLite database is healthy: schema version matches latest migration, no pending migrations, no module profile errors. Run after:
- `ds migrate` (verify migrations applied)
- Manual DB changes or backup restore

Returns `ready: true` when the DB is at the current schema version with no profile errors.

#### `ds doctor` — Claude Code integration plane
Checks the Claude Code integration is wired correctly: dispatcher hooks present, skills installed and current, agents deployed, routing triggers covered, installed version current. Run after:
- `ds self-install --repo <checkout> --config-root <root> --execute` (or `ds integrate install claude_code --config-root <root> --execute` from the installed app)
- Manual edits to `~/.claude/settings.json` or `CLAUDE.md`
- Upgrading Dream Studio or before starting a new session

Returns `status: pass` when the integration layer is fully wired and current.

These commands are independent. A passing `ds validate` does NOT mean the integration is wired; a passing `ds doctor` does NOT mean the DB schema is current. Use both for full coverage.

```powershell
ds validate
ds doctor
```

### Personalizing from session history
```powershell
ds memory ingest-sessions
```

Dream Studio extracts error patterns, skill usage, architecture documents, and technology signals from your existing Claude Code session history in `~/.claude/projects/`. You will be asked for consent before anything is stored. Raw conversation content is never stored.

---

## Platform detection

Dream Studio detects the host OS, shell, Python version, and terminal at install time and persists the profile at `~/.dream-studio/state/platform.json`. This lets the product surface shell-correct commands in error messages and diagnostic output. To refresh the profile (e.g. after switching shells), run `ds doctor`.

---

## CI/CD

Pull requests run a multi-OS smoke gate (Linux, macOS, Windows) that checks:

- **Format** (`black --check`)
- **Lint** (flake8 baseline)
- **Contract docs drift** — detects domain doc staleness on impacted files
- **Contract Atlas lifecycle** — verifies contract Atlas publication state
- **Dependency scan** (`pip-audit`) — flags known CVEs in requirements

The full test suite (with coverage gate) runs via the **Full CI** workflow on every push to `main` and can be triggered manually from GitHub Actions.

Release candidates are validated via the **Release Validation** workflow before any tag is created.

---

## Local development on Windows

On Windows, the spool ingestor installs a module-level console control handler that absorbs spurious SIGINT signals delivered during filesystem and SQLite operations. This is fully automatic and requires no setup. Real Ctrl+C is preserved (two signals within 1 second forward to the default handler). On Linux this code is inactive. The CI matrix includes Windows runners so cross-platform regressions are caught automatically. See `backlog.md` for the investigation history.

---

## License and Publication Boundary

Licensed under **Apache-2.0**. See `LICENSE` for the full text.

Dream Studio maintains a Contract Atlas — a registry of integration boundaries, adapter surface contracts, and stability guarantees for each compiler/installer pair. Adapters that implement the Contract Atlas interface are covered by the Publication Boundary: canonical skill definitions, the packs.yaml schema, the SQLite schema, and the CLI public command surface are stable across minor versions. Private runtime state in `~/.dream-studio/` is not covered.

See [INSTALL.md](INSTALL.md) for a standalone installation reference.

<!-- Last reviewed 2026-05-20 — public sanitized Contract Atlas export refresh hardened against POSIX absolute paths in core/shared_intelligence/contract_atlas.py; no policy change required here. -->
<!-- Last reviewed 2026-05-27 — Phase 18.1.18: INSTALL.md added. Node.js 24 CI opt-in applied. -->

<!-- Last reviewed 2026-05-27 — fix/ci-gate-db-path-collision: ci_gate.py _isolated_test_env() now uses separate mkdtemp calls for HOME and DREAM_STUDIO_DB_PATH so conftest.guard_real_homedir's _db_redirected check returns True and the CI abort guard does not fire on test DB writes. No release gate policy change; this is a CI isolation bug fix only. -->

<!-- Last reviewed 2026-05-28 — fix/linux-ci-failures-batch2: 37 Linux CI failures repaired. Changes span: canonical_events table isolation, migration 078 (memory_entries), adapter projection file generation (7 new), publication readiness scan exclusions, cloud backup test mock, TA6 milestone direct SQL, context threshold hook _emit_harvest, ML routes sqlite3 import cleanup. No README policy change required. -->

<!-- Last reviewed 2026-05-29 — Phase 18.4.6 migration-risk gate: flake8-baseline.txt stale-entry cleanup + pre-push migration-risk gate added. The migration-risk gate is described in docs/operations/lightweight-github-ci-strategy.md. No README content change required; gate is an internal pre-push enforcement mechanism. -->

<!-- Last reviewed 2026-05-29 — O2 (18.4-consolidation-followup-4): contract_registry.py updated to close two docs-drift coverage gaps (sqlite_bootstrap.py + schema_coherence.py now trigger appropriate domain reviews). No README content change required. -->
