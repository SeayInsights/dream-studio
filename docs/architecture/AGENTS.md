# Agent Architecture — Internal Reference

**Established:** 2026-06-03 (WO 18.9)
**Pattern origin:** WO 18.4.2b (accessibility-expert pilot)

> **Scope:** This document describes Dream Studio's internal agent architecture.
> It is NOT the repo-root `AGENTS.md` (generated contributor instructions) or the
> Codex projection in `adapter-projections/codex/`. This file is for internal
> architectural understanding and onboarding.

---

## How an Agent Is Built

Every domain-expert agent in Dream Studio is **generated** from a row of
`canonical/agents/coverage.yml` by `py -m integrations.compiler.agents --write`.
The generator inlines the mode's skill into the agent file, so the subagent has its
domain knowledge without reading anything. The skill directory remains the single
source of that content — patterns, gotchas, commands, version notes — in a
STRUCTURE.md v2.1 5-file layout.

```
canonical/agents/coverage.yml          ← which skill modes become agents
canonical/agents/devops-engineer.md    ← generated agent: preamble + inlined skill
canonical/skills/infra/modes/devops/   ← source content
  SKILL.md                             ← patterns, anti-patterns, gotchas, commands
  metadata.yml                         ← skill metadata, tier, token tracking
  gotchas.yml                          ← structured gotchas with severity/category
  config.yml                           ← invocation type (subagent-target)
  changelog.md                         ← promotion history, content notes
```

Edit the skill (or the generator), never the generated agent file; the
generated-artifacts gate fails a push where the agent drifted from its sources.

---

## Why This Architecture Exists

Agents that carry their own copy of the content have no skill directory, so no token
attribution, no metadata.yml tier graduation (JIT-pending → Standard → Stable), no JIT
enrichment hooks for Phase 19 adaptive learning, and no structural consistency with
the quality skills. Keeping the content in the skill directory and generating the
agent from it gives all of those, and keeps the two from drifting.

### How subagent dispatch works

When the operator invokes `use devops-engineer to ...` via the Task tool, Claude Code
loads `~/.claude/agents/devops-engineer.md`, which already contains the inlined skill.
Token count reflects the full skill content (~3-5k tokens per skill, more for large
modes).

---

## The 5-File Skill Minimum

Every promoted agent skill has exactly these files:

```
SKILL.md       — All content (verbatim from original agent, frontmatter removed)
metadata.yml   — Skill ID, pack, status, origin, quality metrics
gotchas.yml    — Structured gotchas with severity/category for tooling
config.yml     — Invocation type: subagent-target; fallback standard
changelog.md   — Promotion history; explicit notes on deferred decisions
```

### metadata.yml conventions for promoted agents

```yaml
status: jit-pending          # Promoted verbatim; enrich after first real usage
origin: promoted-from-agent  # Flag for tooling and Phase 19 signal routing
```

`jit-pending` means: we have the content, but haven't validated it in real usage yet.
Phase 19 will refine it based on actual invocations.

---

## How to Add a New Agent

1. **Create the skill directory**: `canonical/skills/<pack>/modes/<mode>/` with the five files above
2. **Write SKILL.md** — the domain content
3. **Write metadata.yml** — set `status: jit-pending`, `origin: promoted-from-agent`
4. **Extract gotchas.yml** — structure each gotcha with `id`, `title`, `description`, `severity`, `category`
5. **Write config.yml** — `invocation.type: subagent-target`, `wrapper_agent: <name>`, `dispatch_path: ~/.claude/agents/<name>.md`
6. **Write changelog.md** — document promotion date, any deferred decisions (like mode splits)
7. **Register in packs.yaml** — add mode to appropriate pack's modes list
8. **Add a row to `canonical/agents/coverage.yml`** and run `py -m integrations.compiler.agents --write`
9. **Validate via Task tool** — invoke the agent, confirm the inlined SKILL.md content loads (~token count matches content size)

---

## Boundary Documentation Conventions

When a skill shares conceptual space with another, document the boundary explicitly in:
- The skill's `metadata.yml` description field
- The skill's `changelog.md` first entry

### Worked example: devops / ops / terraform

These three skills cover adjacent infrastructure concerns. Each metadata.yml description
states the boundary explicitly:

**devops** — "Pre-runtime operational concerns: GitHub Actions CI/CD pipeline design,
OIDC cloud auth setup, release automation, Docker build optimization, branch protection,
and deployment gates."

**ops** — "Audits services for operational readiness: structured logging, health/metrics
endpoints, configuration discipline, graceful shutdown, retry/timeout patterns, and
deployment artifact quality (Dockerfile, k8s)."

**terraform** — "Terraform module design, remote state management... Scope boundary:
terraform covers IaC provisioning; devops covers CI/CD pipelines that deploy that
infrastructure; ops covers the runtime health of the resulting services."

Three distinct concerns: IaC provisioning → pipeline deployment → runtime health.
The 18.9.9 description collision check (Jaccard similarity) validated that all three
descriptions are sufficiently distinct (0 pairs at ≥ 0.50 similarity).

### Other documented boundaries

| Pair | Distinction |
|------|------------|
| mobile ↔ fullstack:frontend (audit) | mobile=native iOS/Android/RN/Flutter; fullstack:frontend audit=web/browser |
| data-engineering ↔ database | data-engineering=pipelines+warehouse; database=application schema integrity |
| research ↔ idea-validation | research=evidence gathering with source hierarchy; idea-validation=fatal flaw stress-testing |
| technical-writing ↔ (none) | No close neighbors in current skill set |

---

## Agent Inventory

`canonical/agents/` is the inventory; `canonical/agents/coverage.yml` maps each agent
to its skill mode. Promoted content is marked `status: jit-pending` until Phase 19
enriches it from real usage signals.

---

## Relationship to Other AGENTS.md Files

**This file** (`docs/architecture/AGENTS.md`) — Internal architecture documentation.
Explains the pattern, rationale, and conventions for Dream Studio contributors.

**`AGENTS.md` (repo root)** — Generated contributor instructions for any coding agent
working on this repository (`integrations/compiler/agents_md.py`). The Codex adapter
projection is `adapter-projections/codex/AGENTS.md`. Not the same audience or purpose.
