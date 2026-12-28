# dream-studio — Contributor Instructions

Instructions for working **on** this codebase.

Operator instructions for an installed Dream Studio (skill routing, `ds` CLI
commands, the SQLite authority, the blocking hooks) belong to the projection the
installer writes to `~/.claude/CLAUDE.md` and the uninstaller removes. They do not
ship in the Python distribution and are not repeated here, so a session without Dream Studio
installed is not steered at a runtime that does not exist. This file covers working
on the repository.

## Running tests

Pytest output on Windows + PowerShell can be UTF-16-encoded and report misleading
exit codes. To run tests reliably, write the output to a temp directory:

```powershell
$out = Join-Path $env:TEMP 'pytest-output.txt'
py -m pytest <args> > $out 2>&1
Get-Content $out -Encoding UTF8
```

Ignore the exit code from the first command. The pytest summary line in the file
(`=== N passed in X.XXs ===`) is authoritative.

If output is truncated, run via cmd instead:

```powershell
cmd /c "py -m pytest <args>"
```

Windows SIGINT handling is already configured in `spool/ingestor.py` (module-level
CTRL_C handler) and `tests/conftest.py` (pytest-level SIGINT handler). No env vars
or workarounds needed.

A test must give the same answer on every machine. It builds the home, the git
repository and the install it needs in a temporary directory; it does not read
`~/.claude`, `~/.dream-studio`, a sibling checkout, `origin/main` or the working
directory, and `py -m core.gates.test_isolation` fails the push when it does. A check
that is really about one machine (is the operator's install current?) lives in
`tests/install_checks` (or, when it needs a unit module's fixtures, beside them), is marked
`install_check`, is never collected by default, and is run on purpose with
`py -m pytest -m install_check tests`. It fails, rather than skips, when the install is
absent. A test that calls a paid model through the `claude` CLI is one of these.

The full unit suite takes roughly 35 minutes on Windows and does not OOM.

## Gates

The repository's own quality gates are declared in
`canonical/policies/pre-push.yaml` and run with:

```
py -m core.gates.pre_push
```

They are ordinary Python and need no Dream Studio install. A gate that names a
test file or module which does not exist fails before it checks anything, so
`tests/unit/test_gate_manifests_name_real_files.py` resolves every path and
module both that manifest and `.github/workflows/ci.yml` name.

Writing any output? Use a temp directory. Diagnostic output at the repository
root is not wanted, and nothing here should write into `~/.dream-studio`.

## Work orders

Use the `ds` CLI (`C:\Users\danni\AppData\Local\Programs\Python\Python312\python.exe interfaces/cli/ds.py`) to look up, track, and close work orders/tasks in `~/.dream-studio/state/studio.db`:

- Next unblocked work order: `ds project next 29ff0914-b15a-4a84-8bc7-5619cc5240f6`
- Start / inspect tasks: `ds work-order start <wo_id>` · `ds work-order tasks <wo_id>`
- Track progress: `ds work-order task-start <wo_id> <task_id>` · `ds work-order task-done <wo_id> <task_id>`
- Close when done: `ds work-order close <wo_id>` (never `--force` without operator approval)

## GitHub workflow

- **Never push directly to `main`** — always create a feature branch first.
- Check for open PRs (`gh pr list`) before starting, to avoid duplicate work.
- Branch naming: `feat/<topic>`, `fix/<topic>`, `chore/<topic>`.
- Keep PRs small. Split larger work into independent PRs.
- Use the `gh` CLI for GitHub operations, not MCP GitHub tools.
- Never force-push without explicit approval.
- Before pushing to a branch that already has a PR, check whether that PR was
  merged or closed (`gh pr view <branch> --json state`). Never push to a branch
  whose PR is already merged — branch from current `main` instead.

## Commits

- Never add Co-Authored-By or "Generated with" attribution. Never use emoji.
- One logical change per commit. Explain **why**, not what.
- Keep mechanical formatting in its own commit — never mixed with a refactor.

## Before and after a source edit

- Read the relevant git history first. A thing that looks missing is often a
  deliberate deletion: `git log --diff-filter=D -- <path>`.
- Check whether a file is **generated** before editing it. Several checked-in
  artifacts are — `canonical/normative_baseline.json` and others.
  Edit the generator; an edit to the artifact is discarded by the next render.
  `canonical/rules.yml` is NOT one of them: no generator writes it, it is maintained
  by hand, and `core.gates.rule_enforcement` resolves every `enforced_by` node in it.
- Classify what you are touching: product source, generated artifact, test
  fixture, local state, or external target.
- After the change, validate imports, public API and route contracts, read-model
  shapes, and anything reading a SQLite boundary you moved.

## Deploys

Never run `wrangler deploy` or any direct deploy command. Push and let CI handle
it.

## Subagents

Haiku for search and exploration; Sonnet for code changes.
