# Public Release Readiness

This page records the historical public Claude Code plugin release checklist. Dream Studio
no longer publishes an agent-and-skill marketplace plugin. That plugin belongs to the
private `SeayInsights/dream-agent-skills` catalog, which has its own release checks.
Dream Studio's release still requires green CI, a clean publication boundary, a working
Python install without catalog content, and an explicit operator go decision.

## Release-blocking checklist

1. **Green full-ci on main (sustained).** `full-ci.yml` (the full unit suite + `pip-audit`,
   ubuntu-only, post-merge) must be green across a sustained streak on `main` — not a single
   run. The 3-platform `pr-smoke` matrix is necessary but **not sufficient**: it runs a
   focused subset, so `pr-smoke`-green ≠ full-suite-green (the documented runtime/subset gap).
2. **Zero open release-blocking work orders.** No `created` / `in_progress` / `blocked` WO in
   a release-gating milestone.
3. **Publication boundary clean.** `build_repo_publication_readiness` reports the tracked tree
   publication-safe — no secrets, no operator-local paths, and no private state
   (`studio.db` / `files.db` / diagnostics / private evidence) tracked or shipped. See
   `docs/PUBLICATION_BOUNDARY.md`.
4. **Packaging finalized.** The Python distribution installs without catalog content; an
   optional authorized catalog install remains separately usable.
5. **Ship-closeout PASS + operator go/no-go.** `WO-REL-SHIP-CLOSEOUT` records a passing ship
   gate + installed-platform closeout and the operator's explicit **GO**.

## Full-CI baseline

- **Before 2026-08-06:** `main`'s `full-ci` was **red** on every run this session — a
  documented pr-smoke-vs-full-suite gap surfacing three failures in total (out of ~5073
  passing): a fragile dashboard-route test that touched `.path` on non-path route objects, a
  stale outcome-eval test asserting a retired disk `ESC-*.md` escalation file (escalations
  moved to the authority store), and a version-fragile prd-sow wiring assertion that scanned
  `app.routes` for a `.path` some FastAPI versions do not expose on wrapped included routers.
  All three fixed in `WO-REL-CI-BASELINE` (#589 fixed the first two; #590 fixed the wiring
  assertion via `app.openapi()`).
- **Baseline start — first green:** `full-ci` run `31110598731` at commit `9654946e`
  (2026-08-06) is the first green full-suite run on `main`.
- **Sustained-green threshold: N = 5** consecutive green `full-ci` runs on `main`
  (operator-agreed 2026-08-07). A public release requires the streak to reach N — this is the
  `WO-REL-SHIP-CLOSEOUT` gate, **not** the first green run.
- **Streak progress (2026-08-07):** after the oi=40 release work landed, the only interruption
  was one run (#596, the `dist/plugin` commit that shipped non-reproducible `.pyc` — fixed by
  #597). Since that fix, `full-ci` is green for #597, #598, #599, #600 — **4 consecutive**; the
  commit that records this baseline is the 5th run, which on green meets N = 5.

## Versioning

Dream Studio versions with **semver** (`MAJOR.MINOR.PATCH`). The top-level `VERSION` file is
the single source of truth for the Python distribution. The release-readiness gate
(`core/release/versioning.py`) rejects any version that is not valid semver.

- **Pre-1.0 (current: `0.1.0`).** The public surface is real and installable but still evolving;
  a `0.MINOR.PATCH` line makes no stability guarantee across minor bumps. Breaking changes bump
  the minor while in `0.x`.
- **`1.0.0`** is reserved for the first release that commits to a stable skill/CLI/route surface.
- **Releases are cut by the `release` workflow** (manual `workflow_dispatch` with a semver
  version). It runs `core/release/changelog.py --apply`, which bumps the `VERSION` file and
  `pyproject.toml`, prepends the CHANGELOG section from the conventional commits since the last
  release, then opens a release PR.

> Historical note: `VERSION` was previously date-based CalVer (`2026-07-02`). `WO-REL-PACKAGING`
> switched it to semver — the release-readiness gate already required semver, and the update
> check's version-tuple parse silently degraded on the date form.

## Former plugin delivery model (historical)

A github-source marketplace install resolves a plugin's components (`skills/`, `agents/`,
`.mcp.json`) relative to the plugin root and copies files verbatim — it cannot run Dream
Studio's install-time frontmatter synthesis. The canonical skills ship **frontmatter-less**
(single source = `packs.yaml` + `metadata.yml`), so the raw repo tree is not a loadable plugin.

Before the catalog extraction, the public plugin was a **synthesized artifact**:

- `integrations/marketplace/plugin_dist.py::build_plugin_dist` assembled a loadable plugin root
  under `dist/plugin/` — synthesized `name`/`description` frontmatter on each skill (reusing the
  installer's own `synthesize_skill_frontmatter`), the agent cards, `.mcp.json`, and the plugin
  manifest.
- The marketplace `source` was **git-subdir** → `dist/plugin` (a github/repo-root source would
  have resolved the un-loadable raw tree). The former release flow built that artifact.
- **Skill surface contract:** the plugin shipped the **routable pack set** (`packs.yaml`, the
  authoritative user-facing surface). `ds-bootstrap` is excluded — it is a passive system
  component, not a user-invocable skill. `commands` is not a declared component (Dream Studio
  shipped no top-level commands; skills replaced them). The catalog repository now owns
  current plugin assembly and validation.

## How this is enforced

The ship gate reads this checklist; `WO-REL-SHIP-CLOSEOUT` is the executable close-out that
verifies each blocker and captures the operator go/no-go before any public publish.
