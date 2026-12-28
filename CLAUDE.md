# dream-studio — Contributor Instructions

Instructions for working **on** this repository.

## Running tests & gates

- Python: `C:\Users\danni\AppData\Local\Programs\Python\Python312\python.exe` (or `py` if on PATH).
- On Windows PowerShell, redirect noisy pytest output to a temp file (`$env:TEMP`) rather than the repository root.
- Tests must be isolated in temporary directories and must not mutate `~/.dream-studio` or `~/.claude`.
- Quality gates are declared in `canonical/policies/pre-push.yaml` and run with `python -m core.gates.pre_push`.

## Work orders

Use the `ds` CLI (`C:\Users\danni\AppData\Local\Programs\Python\Python312\python.exe interfaces/cli/ds.py`) to look up, track, and close work orders/tasks in `~/.dream-studio/state/studio.db`:

- Next unblocked work order: `ds project next 29ff0914-b15a-4a84-8bc7-5619cc5240f6`
- Start / inspect tasks: `ds work-order start <wo_id>` · `ds work-order tasks <wo_id>`
- Track progress: `ds work-order task-start <wo_id> <task_id>` · `ds work-order task-done <wo_id> <task_id>`
- Close when done: `ds work-order close <wo_id>` (never `--force` without operator approval)

## GitHub workflow

- **Never push directly to `main`** — branch first (`feat/<topic>`, `fix/<topic>`, `chore/<topic>`).
- Check `gh pr list` before starting; use `gh` CLI for GitHub operations.
- Never force-push without explicit approval, and never push to a branch whose PR is already merged.

## Commits

- Never add `Co-Authored-By`, `"Generated with"`, or emoji.
- One logical change per commit; explain **why**, not what.

## Before and after a source edit

- Check `git log --diff-filter=D -- <path>` before assuming something is missing.
- `canonical/rules.yml` is hand-maintained; `core.gates.rule_enforcement` resolves every `enforced_by` node in it.
- After editing, validate imports, contracts, read-model shapes, and SQLite boundaries.
