# Duplicate flag threshold: what was measured before the numbers were fixed

Status: measured 2026-12-20 for work order f4b0cb94. The constants it justifies are `MIN_NODES` and `NEAR_THRESHOLD`
in `core/verified_runs/duplicates.py`; a test fails if this page and those constants disagree.

- Minimum size: 40 syntax nodes
- Near threshold: 0.80

## Method

The sample is every Python function and method under `core/` of Dream Studio at `origin/main` (4e0ace16) outside
`core/verified_runs`: 492 files, 2,983 functions. For each pair of functions of at least the minimum size, with sizes
within a factor of 1.6, the harness computed whether the normalized fingerprints are equal (an exact match) and the
structure similarity (weighted overlap of runs of three syntax node types). Pairs were counted, then a random sample from
each band was read by one person, who judged each pair: would a careful reviewer ask for the two to be merged or one
reused (useful), or are they siblings that should stay separate (not useful).

## Counts

| Minimum size | Functions searched | Exact pairs | Near pairs at 0.80 or more | at 0.90 or more |
|---|---|---|---|---|
| 20 nodes | 2,660 | 139 | 225 | 170 |
| 40 nodes | 2,104 | 73 | 142 | 104 |
| 60 nodes | 1,633 | 6 | 43 | 21 |

Below 40 nodes the exact pairs are mostly tiny helpers (`_truthy`, `_columns`) that were copied on purpose; at 60 nodes
nearly all real copies are gone. 40 keeps the genuine copy-paste helpers and drops the one-line getters.

## What the flags looked like (minimum size 40)

| Band | Pairs sampled | Judged useful | Not useful |
|---|---|---|---|
| Exact (normalized fingerprints equal) | 10 | 8 | 2: a lazy-module `__getattr__` idiom, an Enum `_missing_` hook |
| Near, 0.90 and above | 8 | 5 | 3: sibling queries and lifecycle hooks that differ only in constants |
| Near, 0.80 to 0.90 | 8 | 3 | 5: sibling getters in one module, projection `handle` methods |
| Near, 0.70 to 0.80 | 8 | 2 | 6: sibling functions with different purposes |

Judged false-positive rates from those samples: exact about 20%, near at 0.80 or more about 50% (8 of 16 not useful),
near at 0.70 to 0.80 about 75%. The threshold is therefore 0.80: below it most flags are noise, and a one-line change to
a function of about 140 nodes already scores between 0.80 and 0.90, so a higher threshold would miss the near copy this
check exists to find. A function added to a repository like this one has at most about a one in five chance of being flagged
against something that is already there.

## What this does not establish

- The sample is small (34 pairs) and one person judged it. The rates are an order of magnitude, not a measurement with an
  interval.
- It is one repository. A repository with less boilerplate will flag less; one with more will flag more.
- Structure similarity ignores names and constants, so two functions that differ only in a table name or a status string
  score 1.0 and are reported as near, with that stated in the reason. Whether they should be merged is the reviewer's
  call.
- A copy that restructures the logic (a different loop shape, a helper extracted) is not found. Exact matching catches
  renames and reformatting; similarity catches small edits; neither catches an independent rewrite of the same behavior.
- Python only.

## How a flag is resolved

An exact duplicate is resolved by reuse (the final tree no longer adds the function) or by the owner's approval; a stated
reason does not resolve it. A near candidate is resolved by reuse, by the owner's approval, or by a reason recorded for
each candidate (at least 20 characters, not a placeholder). Every justification and every override is listed in the run's
review view.
