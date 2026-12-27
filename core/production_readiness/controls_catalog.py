"""Control-definition data and catalog assembly.

WO-GF-READINESS-INSIGHTS: split from ``core/production_readiness/controls.py``.
No logic changes — extracted verbatim.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.security.lifecycle import build_security_lifecycle_gate

from .controls_shared import FULL_REVIEW_EVENTS

CONTROL_STATES = ("pass", "fail", "warn", "not_applicable", "manual_review", "unknown")


PRODUCTION_CONTROL_SEEDS: tuple[
    tuple[str, str, str, str, tuple[str, ...], tuple[str, ...]], ...
] = (
    (
        "database_readiness",
        "database_readiness",
        "Database Readiness",
        "Check schema, migration, rollback, transaction, backup, and data-boundary readiness.",
        ("database_change",),
        ("project_intake", "release_merge", "database_change", "live_cutover"),
    ),
    (
        "api_resilience",
        "api_resilience",
        "API Resilience",
        "Check auth, object authorization, validation, rate limiting, error handling, and abuse controls.",
        ("api_surface", "runtime_change", "security_change"),
        ("project_intake", "release_merge", "deployment", "live_cutover"),
    ),
    (
        "caching_correctness",
        "caching_correctness",
        "Caching Correctness",
        "Check cache scoping, invalidation, stale behavior, poisoning risk, and sensitive data isolation.",
        ("cache_change", "runtime_change", "api_surface"),
        ("release_merge", "deployment", "live_cutover"),
    ),
    (
        "accessibility_review",
        "accessibility_review",
        "Accessibility Review",
        "Check keyboard, focus, contrast, labels, forms, screen reader semantics, and responsive states.",
        ("frontend_change",),
        ("project_intake", "release_merge", "publication"),
    ),
    (
        "observability_logging",
        "observability_logging",
        "Observability And Logging",
        "Check redaction, auditability, alerts, incident handoff, and operational visibility.",
        ("observability_change", "runtime_change", "api_surface"),
        ("project_intake", "release_merge", "deployment", "live_cutover"),
    ),
    (
        "performance_scalability",
        "performance_scalability",
        "Performance And Scalability",
        "Check query/API latency risk, concurrency, timeouts, resource use, and load-test evidence.",
        ("performance_change", "database_change", "api_surface", "runtime_change"),
        ("project_intake", "release_merge", "deployment", "live_cutover"),
    ),
    (
        "dependency_supply_chain",
        "dependency_supply_chain",
        "Dependency And Supply Chain",
        "Check vulnerable dependencies, provenance, SBOM evidence, lockfiles, and update policy.",
        ("dependency_supply_chain",),
        ("release_merge", "dependency_change", "publication"),
    ),
    (
        "code_quality_architecture",
        "code_quality_architecture",
        "Code Quality And Architecture",
        "Check dead code, duplication, boundaries, lint/type/test gates, and maintainability risk.",
        ("code_change", "architecture_change"),
        ("project_intake", "release_merge", "major_architecture_change"),
    ),
    (
        "privacy_compliance_applicability",
        "privacy_compliance_applicability",
        "Privacy And Compliance Applicability",
        "Classify sensitive data, legal review needs, retention, deletion, and external sharing.",
        ("privacy_change", "security_change", "api_surface", "database_change"),
        ("project_intake", "release_merge", "publication", "external_project_onboarding"),
    ),
    (
        "release_readiness",
        "release_readiness",
        "Release Readiness",
        "Check release gate evidence, rollback, publication boundary, docs drift, and unresolved blockers.",
        ("release_change", "publication", "runtime_change"),
        ("release_merge", "publication", "deployment", "live_cutover"),
    ),
    (
        "backup_restore_rollback",
        "backup_restore_rollback",
        "Backup, Restore, And Rollback",
        "Check backup, restore rehearsal, rollback evidence, and destructive-change containment.",
        ("database_change", "runtime_change", "release_change"),
        ("release_merge", "database_change", "deployment", "live_cutover"),
    ),
)


def production_readiness_control_catalog(*, repo_root: Path | None = None) -> dict[str, Any]:
    """Return reusable control definitions and skill/control overlap decisions."""

    security_gate = build_security_lifecycle_gate(
        repo_root=repo_root, lifecycle_event="release_merge"
    )
    controls = [_security_control_definition(row) for row in security_gate["applicability"]]
    controls.extend(_production_control_definitions())
    return {
        "model_name": "secure_production_readiness_control_catalog",
        "derived_view": True,
        "primary_authority": False,
        "canonical_security_framework": "47_enterprise_security_controls",
        "control_count": len(controls),
        "control_families": sorted({control["category"] for control in controls}),
        "controls": controls,
        "allowed_states": list(CONTROL_STATES),
    }


def _security_control_definition(row: dict[str, Any]) -> dict[str, Any]:
    category = row["category_id"]
    return {
        "control_id": row["control_id"],
        "name": row["name"],
        "category": "47_enterprise_security_controls",
        "control_family": category,
        "skill_owner": _skill_owner_for_category(category),
        "workflow_owner": "production_readiness_workflow",
        "applicability_rules": {
            "impact_categories": [category, "security_change"],
            "lifecycle_events": sorted(FULL_REVIEW_EVENTS),
        },
        "required_evidence": ["control applicability record", "security review evidence refs"],
        "states": list(CONTROL_STATES),
        "blocking_policy": "fail_or_unknown_blocks_release; deferred controls require manual review",
        "remediation_path": "security remediation Work Order or accepted-risk decision",
        "project_health_impact": "open findings and unknown controls degrade health",
        "project_readiness_impact": "manual review/open findings hold readiness",
        "release_readiness_impact": "blocks or holds release until resolved",
        "contract_atlas_maturity_impact": "security_lifecycle_gate",
        "overlap_mapping": "skills/security plus skills/quality secure where applicable",
        "supersession_status": "map_existing_skill_to_control",
    }


def _production_control_definitions() -> list[dict[str, Any]]:
    controls: list[dict[str, Any]] = []
    for index, (control_id, family, name, purpose, categories, events) in enumerate(
        PRODUCTION_CONTROL_SEEDS,
        start=1,
    ):
        controls.append(
            {
                "control_id": f"PR-{index:03d}",
                "name": name,
                "category": family,
                "control_family": family,
                "skill_owner": control_id,
                "workflow_owner": "production_readiness_workflow",
                "applicability_rules": {
                    "impact_categories": list(categories),
                    "lifecycle_events": list(events),
                },
                "required_evidence": _required_evidence_for_family(family),
                "states": list(CONTROL_STATES),
                "blocking_policy": _blocking_policy_for_family(family),
                "remediation_path": f"{family} remediation Work Order",
                "project_health_impact": "current blockers affect health only when evidence-backed",
                "project_readiness_impact": "missing or failed applicable evidence holds readiness",
                "release_readiness_impact": "release held when applicable evidence is missing or failed",
                "contract_atlas_maturity_impact": "production_readiness_workflow",
                "overlap_mapping": _overlap_for_family(family),
                "supersession_status": _decision_for_family(family),
                "purpose": purpose,
            }
        )
    return controls


def _required_evidence_for_family(family: str) -> list[str]:
    common = ["control applicability record", "evidence refs"]
    family_specific = {
        "database_readiness": ["migration/rollback evidence", "schema/index/constraint review"],
        "api_resilience": ["route/API evidence", "auth/input/error handling review"],
        "caching_correctness": ["cache key/invalidation/TTL evidence"],
        "accessibility_review": ["keyboard/focus/contrast/semantic evidence"],
        "observability_logging": ["logging redaction and alert evidence"],
        "performance_scalability": ["latency/concurrency/resource evidence"],
        "dependency_supply_chain": ["dependency audit or SBOM/provenance evidence"],
        "code_quality_architecture": ["lint/type/test/architecture-boundary evidence"],
        "privacy_compliance_applicability": ["data classification and legal review evidence"],
        "release_readiness": ["release gate, rollback, docs drift, and publication evidence"],
        "backup_restore_rollback": ["backup/restore rehearsal and rollback evidence"],
    }
    return common + family_specific.get(family, [])


def _blocking_policy_for_family(family: str) -> str:
    if family in {
        "privacy_compliance_applicability",
        "release_readiness",
        "backup_restore_rollback",
    }:
        return "missing_applicable_evidence_holds_release"
    return "failed_applicable_control_blocks; missing_evidence_marks_partial"


def _overlap_for_family(family: str) -> str:
    mapping = {
        "dependency_supply_chain": "security catalog plus ci_gate pip-audit",
        "code_quality_architecture": "quality harden, structure-audit, lint/format gates",
        "release_readiness": "ci_gate, release versioning, docs drift gate",
        "accessibility_review": "skills/website/modes/accessibility/SKILL.md",
    }
    return mapping.get(family, "new specialized readiness owner")


def _decision_for_family(family: str) -> str:
    if family in {"dependency_supply_chain", "code_quality_architecture", "release_readiness"}:
        return "map_existing_skill_to_control"
    if family == "accessibility_review":
        return "strengthen_existing_skill"
    return "create_new_skill"


def _skill_owner_for_category(category: str) -> str:
    if category == "dependency_supply_chain":
        return "dependency_supply_chain"
    if category == "dynamic_runtime_testing":
        return "api_resilience"
    if category == "compliance_governance_operational":
        return "privacy_compliance_applicability"
    return "security_review"
