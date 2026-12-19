# Error Handling - Project Intelligence

Common error scenarios and recovery steps.

## Path Errors

**Path not found:**
```
[ERROR] Path does not exist: {path}
Please provide a valid project directory.
```

**Not a directory:**
```
[ERROR] Path is not a directory: {path}
Please provide a directory path, not a file.
```

## Engine Errors

**Analysis engine not available:**
```
[ERROR] Project intelligence engine not installed
The intelligence mode requires Waves 0-4 of project-intelligence to be complete.
Missing module: control.analysis.engine

To install, run the project-intelligence build workflow.
```

**Analysis failed:**
```
[ERROR] Analysis failed: {error_message}

The error is re-raised to the caller.
```

An analysis can register the project before a later phase fails. A failed run can leave the
project row, completed-phase events, and a PRD if the failure happened after synthesis.
The event stream includes `analysis.started`, one `analysis.*_completed` event for each
phase that finished, and `analysis.failed` carrying
`run_id`, `project_id` and `error_message`. The engine writes them to the event spool
(`~/.dream-studio/events/spool/`); they reach the database when `ds spool ingest` runs.
Bugs are emitted as security findings (they reach `security_events` after `ds spool ingest`);
violations and improvements are not stored. A run that failed before synthesis has no PRD.

## Run type

Only `run_type="full"` is supported. Unsupported values raise `ValueError` before project
registration or an `analysis.started` event; they do not start a partial scan.

## Recovery Steps

1. Check path exists: `test -d <path>`
2. Verify engine installed: `py -c "from control.analysis.engine import analyze_project"`
3. Ingest the spool so the events reach the database: `ds spool ingest`
4. Find the failure: `sqlite3 ~/.dream-studio/state/studio.db "SELECT event_timestamp, payload FROM ai_canonical_events WHERE event_type = 'analysis.failed' ORDER BY event_timestamp DESC LIMIT 5"` (the payload is JSON with `run_id`, `project_id` and `error_message`; no error log file is written)
