---
dream_studio:
  skill_id: ds-analyze
  pack: analyze
  mode: intelligence
  mode_type: analysis
  inputs: [project_path, analysis_options, stack_context]
  outputs: [prd_document, health_score, violations, bugs, improvements]
  capabilities_required: [Read, Grep, Bash, Write]
  model_preference: sonnet
  estimated_duration: 15-45min
  write_posture: independent
  lifecycle: published
name: intelligence
description: Comprehensive project intelligence analysis with stack detection, PRD generation, and health scoring
triggers: ["analyze project:", "project intelligence:", "scan codebase:"]
model_tier: sonnet
---

# Analyze — Project Intelligence

## Before you start
Read `gotchas.yml` in this directory if it exists.

## Trigger
`analyze project: <path>`, `project intelligence: <path>`, `scan codebase: <path>`

## Purpose
Detect the stack, run limited architecture and bug pattern checks, and generate a PRD with a 0-10 score from those checks. Source-backed stack research is not implemented; report that status explicitly.

## When to use
Initial codebase inventory | a repeatable scan of the implemented checks

## Workflow

### 1. Validate path & check engine
Extract path (default: `.`), verify it exists. Import `control.analysis.engine.analyze_project` (fail if missing).

### 2. Select the supported mode
Only `full` is implemented. The engine rejects other `run_type` values before registering a project.

### 3. Run & display
```python
from control.analysis.engine import analyze_project
result = analyze_project(path=Path("<path>"), run_type="full")
```
Display the score as a limited scan result, the detected stack, findings, research status, and the returned PRD path.
See `reference/output-format.md` for template.

## Examples

**Current project:**
```
analyze project:
```

**Specific path:**
```
analyze project: ~/builds/my-app
```

## Output files
- **PRD**: `~/.dream-studio/projects/<project-name>/planning/specs/prd.md` (also stored as a document; it is not written into the analyzed project)
- **Database**: `~/.dream-studio/state/studio.db`
  - `business_projects` - the analyzed project is registered here when it is not already
  - `ai_canonical_events` - one `analysis.*` event per phase, after `ds spool ingest`
    (the engine writes them to the spool, `~/.dream-studio/events/spool/`)
- **Documents**: `~/.dream-studio/state/files.db`, table `ds_documents` - a copy of the PRD,
  with an FTS5 index

Detected bugs are also written as security findings: each is emitted through
`emit_security_finding` to the spool and, after `ds spool ingest`, lands in `security_events`
(best-effort; a failure to emit never fails the run). Violations and improvements are not
stored anywhere; they, the bugs and the health score are returned in the result, and the PRD
lists the detected bugs.

## Error handling
See `reference/error-handling.md` for full error scenarios and recovery steps.

## Integration with other skills

**Fix violations:**
```
Invoke `ds-quality` in `debug` mode.
# Context: Top 3 critical violations
```

**Implement improvements:**
```
Invoke `ds-core` in `plan` mode.
# Context: Top 5 high-priority improvements
```

**Security review:**
```
Invoke `ds-security` in `review` mode.
# Context: Security-related bugs
```

## Reference files
- `reference/output-format.md` - Display template
- `reference/error-handling.md` - Error scenarios
- `reference/health-interpretation.md` - Health score guide
