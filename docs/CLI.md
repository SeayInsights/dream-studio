# Dream Studio CLI Reference

The `ds` command is the operator surface over the SQLite authority. Every command reads or
mutates authority state and prints the returned record. This reference is moved out of the
README so the README can stay focused on what the substrate guarantees; it is the complete
command surface.

## Project
| Command | Description |
|---------|-------------|
| `ds project register --name "Name" --path <dir>` | Register a new project and write marker |
| `ds project list` | List registered projects |
| `ds project set-active <id>` | Set the active project |
| `ds project status <id>` | Show milestone and work-order summary |
| `ds project next <id>` | Return the next open work order |
| `ds project deactivate <id>` | Deactivate a project |

## Work Order
| Command | Description |
|---------|-------------|
| `ds work-order start <id>` | Start a work order and write context.md |
| `ds work-order start <id> --checkout <path>` | Start against a specified checkout of the registered Git repository |
| `ds work-order bind-checkout <id> --checkout <path> --base <sha> [--end <sha>] --reason "..."` | Correct a created, in-progress, or blocked work order's checkout and range; extend a reviewed end after CI failure within the same checkout |
| `ds work-order list` | List work orders |
| `ds work-order close <id>` | Close a work order (gate-checked) |
| `ds work-order task-done <wo_id> <task_id>` | Mark a task complete |
| `ds work-order tasks <id>` | List tasks for a work order |
| `ds work-order block <id> --reason "..."` | Block a work order |
| `ds work-order unblock <id>` | Unblock a work order |
| `ds work-order affirm-impact <id> [--auth\|--contract\|--migration\|--changelog\|--note]` | Record the change-impact affirmation the close gate requires |

When `start` runs from a linked checkout of the registered repository, Studio records that
checkout automatically. Use `--checkout` to select it explicitly from another directory.
For a work order started before this behavior, `bind-checkout` requires the full base SHA
before its changes. Supply the current checkout HEAD as `--end` when tasks are complete.
An order already in review must be blocked before correction, then sent to review again.
The correction retains the previous boundary and its reason. A separate marker records that
the work order is bound, so a missing or corrupt boundary cannot silently restore the
registered checkout. A missing checkout or a checkout whose HEAD leaves the recorded base
also blocks verification and close until the binding is repaired.
A failed review verdict can be followed by a checkout correction: Studio archives that
failed verdict and keeps it blocking until a fresh review replaces it. A passing verdict
can be superseded only when the work order is in `ci_issues`, the checkout and base are
unchanged, and the new end descends from the reviewed end. If the recorded end is not
even a descendant of its own base, Studio permits a same-checkout correction in
`ci_issues` after a prior verdict; a valid divergent end remains blocked. Studio
archives the prior verdict and records a failing placeholder so a fresh review is
required. An unreadable
verdict cannot be rebound. If commits were already attributed to the old
checkout, Studio archives that list and records the commits in the corrected range.

## Milestone
| Command | Description |
|---------|-------------|
| `ds milestone list <project_id>` | List milestones for a project |
| `ds milestone close <id>` | Close a milestone |
| `ds milestone status <id>` | Show milestone detail and open gate checks |

## Design Brief
| Command | Description |
|---------|-------------|
| `ds design-brief show <project_id>` | Show project design brief |
| `ds design-brief create <project_id>` | Create a draft design brief |
| `ds design-brief lock <brief_id>` | Lock a design brief (human approval gate) |
| `ds design-brief update <id> --field X --value Y` | Update a field |

## Skill
| Command | Description |
|---------|-------------|
| `ds skill invoke ds-project:scope` | Invoke a skill |
| `ds skill list` | List available skills |

## Spool
| Command | Description |
|---------|-------------|
| `ds spool ingest` | Ingest pending spool events into SQLite |
| `ds spool archive` | Archive processed spool events |

## Integrate
| Command | Description |
|---------|-------------|
| `ds integrate detect` | Detect installed AI tools |
| `ds integrate status` | Integration health summary |
| `ds integrate install claude_code --execute` | Install Claude Code integration without optional agents; `--agents` is refused |
| `ds integrate install claude_code --dry-run` | Simulate install |
| `ds integrate install <tool> --agents <names>` | Refused for every provider; install optional agents with `dream-catalog` |
| `ds integrate doctor` | Full health report |

## Memory
| Command | Description |
|---------|-------------|
| `ds memory ingest-sessions` | Harvest intelligence from Claude Code session history |
| `ds memory ingest-sessions --dry-run` | Preview harvest counts without writing |

## Verification & enforcement
| Command | Description |
|---------|-------------|
| `ds prove` | Run the four-claim substrate demonstration against a disposable scratch project (CI-usable; non-zero exit on any failure). `--json` for machine output. |
| `ds grader profiles` | Print which provider will grade each verify role (role → provider) |
| `ds enforce tier` | Print the currently resolved enforcement tier (off/observe/warn/enforce) |
| `ds enforce report [--since <iso>]` | What would have been blocked at the observe/warn tier, grouped by rule |

## Health checks
| Command | Plane | Description |
|---------|-------|-------------|
| `ds validate` | DB authority | Schema version, migrations, module profiles |
| `ds doctor` | Claude Code integration | Skills, agents, hooks, routing, version |
| `ds version` | — | Show Dream Studio version |
| `ds status` | — | Show installed runtime status |
