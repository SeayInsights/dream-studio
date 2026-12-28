# Command-line scripts

`ds` (`ds.py`, entry `ds_entry.py`) is the command surface; `commands/` holds its subcommands.
The scripts below are standalone helpers in this directory. Run them from the repository root,
for example `py -m interfaces.cli.ci_gate`. Each has `--help`; the table gives the first line
of the module's own docstring.

| Script | Purpose |
|--------|---------|
| `backfill_token_sessions.py` | Backfill raw_sessions with attribution and duration data from token-log.md |
| `check_migrations.py` | Check migration status and verify tables/views |
| `ci_gate.py` | run all quality checks and report pass/fail as JSON |
| `ds.py` | Global Dream Studio command surface |
| `ds_entry.py` | Global entry point for the ds CLI |
| `ds_escalation.py` | operator escalation surface (WO-FILESDB-C4B S2) |
| `ds_files.py` | artifact store queries |
| `ds_gate.py` | one turn's gate decisions, without the tool input |
| `ds_route.py` | Which implementation answers a `ds` command: the Rust `ds-rs` binary or this Python CLI |
| `ds_spool.py` | ds spool subcommands (Slice 3 + lifecycle commands) |
| `ds_usage.py` | one turn that reported its own token counts |
| `ds_work_order.py` | File-backed Work Order CLI for Phase 16B |
| `init_security_state.py` | init_security_state.py |
| `lesson_queue.py` | CLI for draft lesson triage (DB-backed) |
| `lint_baseline.py` | Compare flake8 output against the committed Dream Studio lint baseline |
| `migrate_to_db.py` | One-time migration: ingest existing metadata files into SQLite |
| `projection_cli.py` | CLI command handler for `ds projection ...` commands |
| `pulse_collector.py` | Pulse collection logic extracted from on-pulse hook |
| `pulse_memory_search.py` | SQLite FTS5-based semantic memory search for dream-studio |
| `repo_publication_readiness.py` | Check or refresh Dream Studio repo publication readiness evidence |
| `research_cache.py` | CLI for managing the advisory local Dream Studio research cache |
| `resume_from_handoff.py` | reads a handoff from database or JSON and produces a structured session briefing |
| `runtime_preflight.py` | Read-only local runtime preflight for Dream Studio |
| `runtime_recovery.py` | Read-only local runtime recovery diagnostics for Dream Studio |
| `session_analytics.py` | Parse historical session data, detect patterns, produce trend reports |
| `setup.py` | first-run setup, doctor check, and update |
| `source_ranker.py` | Automated triangulation scoring for research sources |
| `spec_risk_check.py` | Scan for relevant prior experience before writing a spec |
| `studio_backup.py` | Local and cloud backup CLI for dream-studio's SQLite database |

Behaviour is documented where it lives: in the module docstrings, in
[docs/CLI.md](../../docs/CLI.md) for the `ds` commands, and in
[docs/verified-runs/](../../docs/verified-runs/) for `ds verified-run`.
