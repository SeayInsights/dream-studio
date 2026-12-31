# File Structure Authority Policy

## Purpose

This policy defines where Dream Studio canonical artifacts, generated local artifacts, Work Order evidence, approvals, reports, handoffs, contracts, security artifacts, and projection outputs belong.

It aligns with:

- `docs/contracts/artifact-format-policy.md`
- `docs/contracts/security-review-report-artifact-contract.md`

This policy is documentation/static-test guidance only. It does not move files, reorganize the repository, implement an enforcement engine, add runtime behavior, create database/event-ledger integration, or authorize target repository access.

## Authority Model

Location authority and format authority are separate but connected:

- The artifact-format policy decides whether an artifact is canonical source or generated/rendered projection.
- This file-structure policy decides where that artifact belongs.
- A correct format in the wrong location is still structure drift.
- A generated artifact in a canonical source location does not become canonical by placement alone.
- A target-repo artifact copied into Dream Studio does not become Dream Studio source unless a later Work Order explicitly creates a redacted, approved, file-backed Dream Studio artifact.

## Canonical Repo-Owned Locations

Repo-owned canonical files belong in the Dream Studio repository when they define source contracts, operations guidance, architecture, code, interfaces, tests, or validation schemas.

| Location | Canonical role | Git ownership |
| --- | --- | --- |
| `docs/contracts/` | Contract and policy source documents. | Commit when changed intentionally. |
| `docs/operations/` | Operational guidance and procedures. | Commit when changed intentionally. |
| `docs/architecture/` | Architecture decisions, diagrams, and design source. | Commit when changed intentionally. |
| `core/` | Dream Studio core source code. | Commit when changed intentionally. |
| `interfaces/` | CLI, adapter, and external interface source code. | Commit when changed intentionally. |
| `tests/` | Static, unit, contract, and regression tests. | Commit when changed intentionally. |
| `schemas/` | Future schema source if contract schemas are introduced. | Commit only when a schema contract or implementation phase explicitly creates it. |

Do not create duplicate contract roots such as `contracts/`, `contract/`, `docs/policies/`, or `docs/specs/contracts/` unless a later Work Order updates this policy and explains the authority split.

Architecture Decision Records (ADRs) and pre-implementation spec contracts record the *reasoning behind* the design and are operator-local (WO 2c60ce5f): their bodies live in the file DB docstore (`ds files ... adr/…`, `specs/…`), **not** the repo. The repo hosts only their *descriptive system* — the `docs/adr/` and `docs/specs/` format templates + convention READMEs — plus the docstore-based ratified-spec close gate. This keeps the repo to "how the product is designed and each piece's role" while the decision thought-process stays private.

## Generated Local Meta Locations

Generated local narrative artifacts belong under the user's Dream Studio meta root. They are local evidence/projection artifacts by default and are not repo-owned source unless a later Work Order intentionally promotes a redacted fixture or contract example into the repo.

Baseline generated local locations:

| Location | Artifact role |
| --- | --- |
| `~/.dream-studio/meta/audit/` | Phase reports, generated Handoff Packet prompts, audit notes, and local narrative evidence. |

Work Order state is not stored under the meta root. The authority holds it (see "Work Order Records").

Generic public docs should use portable paths. Absolute Windows paths belong only in local file-backed operator reports, handoffs, evidence, or target-specific context that is not published as generic product documentation.

## Work Order Records

A Work Order has no directory of files. Its state is held by the Dream Studio authority, keyed by the Work Order id, and its long-form security documents are kept beside it in a docstore:

| Record | Where it is held |
| --- | --- |
| Work Order and its tasks | The `business_work_orders` and `business_tasks` projections, rebuilt from events. |
| Ceremony artifacts: operator decisions, decision requests, escalations, reports, evals, the review verdict, context and the change-impact affirmation | Rows of `business_work_order_artifacts`, keyed by Work Order id, `kind` and `instance_key`. The accepted kinds are `core.work_orders.artifacts.VALID_KINDS`. |
| Security findings | Rows of the `security_events` spine (`finding.recorded` is the `event_kind` the readers select), read by `core/findings/collect.py`. No code in this repository writes them yet. |
| Security review report, evidence, accepted-risk and release-gate documents | The `files.db` docstore: a non-authority store, no event or gate decision reads from it, keyed by the Work Order id as a soft reference. They are written with `ds files write --work-order <work-order-id>` under the logical names `security/review_report.yaml`, `security/evidence/<evidence-id>.yaml`, `security/accepted_risks/<risk-id>.yaml` and `security/release_gate.yaml`. |

The docstore names are logical names, not paths on disk.

Do not write Work Order artifacts into target repositories. Do not spread one Work Order's evidence across unrelated stores unless a report explicitly references the split and explains why.

## Audit Report And Handoff Locations

Phase reports and generated standalone Handoff Packet prompts belong under:

`~/.dream-studio/meta/audit/`

Use these naming patterns:

| Artifact | Naming pattern |
| --- | --- |
| Phase report | `YYYY-MM-DD-phase<phase-id>-<slug>-report.md` |
| Generated handoff prompt | `YYYY-MM-DD-phase<phase-id>-<slug>-prompt.md` |
| Hold or recovery prompt | `YYYY-MM-DD-phase<phase-id>-<slug>-prompt.md` with the handoff type declared inside the packet. |

Reports and Handoff Packets are Markdown source artifacts unless another contract explicitly chooses a different canonical format. Rendered HTML/PDF copies are exports, not report authority.

## Evidence, Approval, Security, And Projection Locations

| Artifact family | Where it is held | Format authority |
| --- | --- | --- |
| Approval or operator decision | `business_work_order_artifacts`, kind `operator_decision`. | JSON strict machine/operator gate. |
| Operator decision request | `business_work_order_artifacts`, kind `decision_request`. | JSON strict machine/operator gate. |
| General evidence | `business_work_order_artifacts`, kinds `report` and `eval`. | Structured text for operator-facing evidence, JSON for strict machine evidence, Markdown for narrative evidence. |
| Security finding | `security_events` row, `event_kind` `finding.recorded` (no writer yet). | Table row. |
| Security review report, evidence, accepted risk, release gate | `files.db` docstore (non-authority), written with `ds files write --work-order <work-order-id>`. | YAML structured security source. |
| Projection output | Derived from the authority on demand; no per-Work-Order copy is stored. | JSON projection record by default. |

## What Belongs In Git

Commit these when intentionally changed by an approved Dream Studio Work Order:

- contract and policy source under `docs/contracts/`;
- operations docs under `docs/operations/`;
- architecture docs under `docs/architecture/`;
- Dream Studio source code under `core/` and `interfaces/`;
- static/unit/contract tests under `tests/`;
- future schema source under `schemas/` when introduced by contract.

Do not commit local operator evidence from `~/.dream-studio/meta/` unless a later Work Order intentionally creates a redacted fixture, sample, or contract example inside the repo.

## What Belongs Under Local Meta

Keep these local under `~/.dream-studio/meta/`:

- phase reports;
- generated Handoff Packet prompts;
- local audit notes.

Local meta artifacts may be referenced by reports and handoffs, but they are not automatically repo-owned source.

## Generated Or Ignored Files

Treat these as generated, local, or export artifacts unless a later contract says otherwise:

- files under `~/.dream-studio/meta/`;
- rendered HTML, PDF, SVG, and PNG exports;
- generated projection records;
- temporary runtime output;
- build output and dist folders;
- target repo snapshots or copied target files;
- scanner outputs, unless an approved Work Order stores them as redacted evidence under local meta.

Generated files must not become canonical source by accident. If a generated output needs to become a fixture, sample, or contract source, create a separate Work Order that explains the promotion, redaction, validation, and location.

## Naming Conventions

| Artifact | Naming rule |
| --- | --- |
| Work Order ID | `wo-dream-studio-<phase-id>-<short-slug>` for Dream Studio work. |
| Phase report | `YYYY-MM-DD-phase<phase-id>-<short-slug>-report.md`. |
| Handoff prompt | `YYYY-MM-DD-phase<phase-id>-<short-slug>-prompt.md`. |
| Work Order artifact | The `kind` (and `instance_key` where the kind is multi-instance) of its `business_work_order_artifacts` row. |
| Security review report | Docstore name `security/review_report.yaml`. |
| Security evidence | Docstore name `security/evidence/<evidence-id>.yaml`. |
| Accepted risk | Docstore name `security/accepted_risks/<risk-id>.yaml`. |
| Release gate | Docstore name `security/release_gate.yaml`. |

Use stable lowercase slugs with hyphens for file and docstore names. Use stable IDs from the artifact contract inside the document.

## Generated-Vs-Canonical Authority Rules

- Canonical repo-owned contracts live under `docs/contracts/`.
- Canonical Work Order records live in the authority, keyed by Work Order id; no directory of per-Work-Order files is canonical.
- Generated reports and handoffs in `~/.dream-studio/meta/audit/` are file-backed evidence for continuity, but they do not replace repo-owned contracts.
- Projection, report, and export artifacts must declare or preserve source artifact refs.
- A projection must not become authority over Work Orders, operator decisions, Handoff Packets, security reports, or release gates.
- Runtime output must not rewrite canonical contracts or local evidence unless a later approved Work Order explicitly grants that mutation.
- If two artifacts disagree, prefer the artifact family authority named in this policy and open a reconciliation Work Order rather than silently choosing the newer file.

## Duplicate Contract Location Rules

- Keep contracts in `docs/contracts/`.
- Keep operational guidance in `docs/operations/`.
- Keep architecture guidance in `docs/architecture/`.
- Do not create parallel contract trees.
- Do not store canonical contracts under `~/.dream-studio/meta/`.
- Do not store target-specific contracts inside target repositories unless a later target-specific Work Order explicitly owns that target contract.
- Samples may live next to the contract they explain, using `.sample.yaml`, `.sample.json`, or a clearly named fixture path.

## Target-Repo Artifact Leakage Rules

Dream Studio must not leak target repository artifacts into Dream Studio source or local meta by accident.

- Do not write generated artifacts inside target repositories unless a later approved Work Order explicitly authorizes target artifact writes.
- Do not copy target source files into Dream Studio contracts, reports, tests, or fixtures unless the copy is explicitly approved, redacted if needed, and necessary for evidence or regression testing.
- Do not commit target repository secrets, `.env` values, private keys, credentials, build outputs, generated dist artifacts, or dependency lockfiles from a target repo into Dream Studio.
- Target file paths may appear in Dream Studio reports and handoffs as references when they are file-backed evidence, but referenced paths are not copied source artifacts.
- Untracked target entries must remain uninspected and unmodified unless a later Work Order explicitly approves that scope.

## Runtime And Projection Guardrails

- Projection records and rendered reports are derived views unless a future contract explicitly says otherwise.
- Projection outputs must read from canonical source artifacts or local operational state and must not create duplicate authority paths.
- Runtime operational stores may be canonical only when the state contract or a later runtime contract names them as authority.
- Report output must not approve risk, mutate repos, run scans, run validation, replace Work Order reports, or overwrite operator decisions.
- Projection exports must include source refs and stale/missing evidence markers when inputs are incomplete.

## Lightweight Enforcement Checklist

Each future Work Order that creates or changes artifacts should answer:

- Is this artifact canonical source or generated projection?
- Does the artifact use the correct format?
- Does the artifact live in the correct location?
- Is the artifact allowed to be committed?
- Is this repo-owned, local-meta-owned, target-repo-owned, or generated?
- Does this create a duplicate authority path?
- Does this accidentally make report output authoritative?
- Does this leak target-repo artifacts into Dream Studio?
- Does this require schema validation now or later?
- Are forbidden paths excluded?

If any answer is unclear, pause the Work Order or create a small contract-stabilization follow-up before moving or generating artifacts.
