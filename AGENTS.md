# dream-studio — Universal Agent Instructions

Instructions for any coding agent (Codex, Cursor, Gemini, Aider, Claude Code, …)
working **on** this repository. `CLAUDE.md` carries the same guidance for Claude
Code, which reads that file automatically.

Operator instructions for an installed Dream Studio (work-order types and close
gates) belong to the projection the installer writes to the
operator's home directory and the uninstaller removes. The independent agent
and skill catalog provides optional content; this file is about the repository.

## Running tests

Pytest output on Windows can be UTF-16-encoded and report a misleading exit code.
Redirect to a file in a temp directory and read that back — the summary line is
authoritative, the exit code is not:

```
py -m pytest <args> > <temp-dir>/out.txt 2>&1
```

The full unit suite takes roughly 35 minutes on Windows and does not OOM.

## Gates

The repository's own quality gates are declared in
`canonical/policies/pre-push.yaml` and run with `py -m core.gates.pre_push`.
They are ordinary Python and need no Dream Studio install.

## Before and after a source edit

- Read the git history first. Something that looks missing is often a deliberate
  deletion: `git log --diff-filter=D -- <path>`.
- Check whether a file is GENERATED before editing it. Several checked-in
  artifacts are, such as `canonical/normative_baseline.json`. Edit the generator —
  an edit to the artifact is discarded by the next render. `canonical/rules.yml` is not one: it is maintained by hand.
- After the change, validate imports, public API and route contracts, read-model
  shapes, and anything reading a SQLite boundary that moved.

## Commits and pull requests

- Never add AI attribution to a commit or a PR body. Never use emoji.
- One logical change per commit; explain why, not what.
- Keep mechanical formatting in its own commit.
- Never push directly to `main` — branch first.
- Write scratch output to a temp directory, never the repository root.
