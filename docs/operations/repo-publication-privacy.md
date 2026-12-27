# Repo Publication Privacy

Dream Studio can be published only when the public repository contains product
source and sanitized public documentation without private operational history.

**2026-06-12 (WO b1961e3e):** No privacy boundary changes. `tests/unit/test_gate_fixture_resurrection.py` added to ci.yml smoke suite — public test source, no private data.

**2026-06-10 (WO-CONSTITUTION-GATES):** No privacy boundary changes. `core/gates/dependency_rules.py` and related tests added — public source, no private data.

## Publication Readiness Command

Run the non-mutating check:

```powershell
python interfaces\cli\repo_publication_readiness.py --strict
```

Refresh public evidence artifacts intentionally:

```powershell
python interfaces\cli\repo_publication_readiness.py `
  --clean-clone-status pass `
  --execute `
  --output-dir docs\publication
```

The checker reads repository source and Git path metadata only. It does not open
operator-local runtime state, mutate SQLite, rewrite history, push, tag,
deploy, or print matched secret values.

Release-gate evidence included in publication or pilot materials must come from
isolated validation runs and sanitized summaries. Raw command output, local
runtime paths, active SQLite locations, private Work Orders, and operator-local
evidence remain private even when the underlying gate passes.

## Public Repo Allowlist

The public repo may contain product source, schema migrations, tests, public
docs, examples, templates, sanitized adapter projections, sanitized demos,
sanitized release notes, and sanitized Contract Atlas exports.

## Private By Default

Do not publish Work Orders, handoffs, local evidence, operator decisions, raw
telemetry, SQLite DBs, backups, private dogfood traces, cutover or rollback
details, private external-project details, local absolute paths, secrets, or
sensitive values.

External project pipeline docs may publish the generic paused-by-default policy,
but not target-specific intake evidence, dirty-state output, validation reports,
or private route decisions. Docker profile docs may publish optional profile
contracts, but not container runtime evidence, mounted paths, secrets, or local
scanner output.

## History Boundary

Current-tree cleanliness is not enough if Git history contains private runtime
artifacts. History rewrite, force-push, tag, push, deploy, cleanup, or
publication requires explicit operator approval and release-policy alignment.

**Phase 18.1.14b (2026-05-25):** Enterprise bring-back added `core/org_intelligence/` and `projections/ml/` to the public repo. Both packages contain no private content, no personal data, no operator-local paths, and no proprietary framing. They are clean OSS source under the main license. Phase 18.1.14c (Git history rewrite) is explicitly deferred and requires separate operator authorization before proceeding.
