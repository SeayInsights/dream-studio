# Output Format - Project Intelligence

Display template for analysis results.

## Summary Output

```
[SUCCESS] Project Intelligence Analysis Complete

Architecture scan score: {audit.health_score}/10
   Limited to implemented architecture checks; verify findings against source.

Stack Detected: {stack.framework}
Research: {research.status} (no current sources consulted when not_researched)

Findings:
   - {violations} architecture violations
   - {bugs} bugs detected
   - {improvements} improvement opportunities

PRD Generated: {prd_path}

View in Dashboard:
   Launch dashboard: ds dashboard --open
   Navigate to Projects tab -> {project_name}

Review the returned findings before deciding what to change.
```

## Detail available in the result

Add detailed section:
```
Detailed Results:
   Run ID: {run_id}
   Project ID: {project_id}
   Duration: {duration}s
   Phases: discovery -> research -> audit -> bugs -> synthesis
```
