# Architecture scan score

The engine starts at 10 and subtracts 2 for each critical violation, 1 for each
high violation, 0.5 for each medium violation, and 0.1 for each low violation.
It clamps the result to 0-10.

The score covers only the patterns implemented in `control.analysis.audit`. Some
complexity and dependency helpers are stubs, and bug patterns are reported
separately. A score of 10 means this scan found no scored violations; it does
not establish overall architecture quality, test coverage, or security.

Review the underlying violations and verify any proposed fix against source
and tests before prioritizing work.
