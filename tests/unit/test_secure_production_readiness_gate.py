from __future__ import annotations

from core.production_readiness import (
    build_secure_production_readiness_gate,
    production_readiness_control_catalog,
)
from core.production_readiness.controls import classify_production_readiness_impact


def test_targeted_readiness_checks_classify_representative_changes() -> None:
    api = classify_production_readiness_impact(
        ["projections/api/routes/project_intelligence.py"],
        lifecycle_event="code_change",
    )
    database = classify_production_readiness_impact(
        ["core/event_store/migrations/040_production_readiness_authority.sql"],
        lifecycle_event="code_change",
    )
    dashboard = classify_production_readiness_impact(
        ["projections/frontend/dashboard.html"],
        lifecycle_event="code_change",
    )

    assert "api_surface" in api["impact_categories"]
    assert "database_change" in database["impact_categories"]
    assert "dashboard_runtime" in dashboard["impact_categories"]


def test_full_release_review_includes_security_and_readiness_controls() -> None:
    gate = build_secure_production_readiness_gate(lifecycle_event="release_merge")

    assert gate["full_review_required"] is True
    assert gate["security_lifecycle_gate"]["source_framework"]["source_control_count"] == 47
    assert gate["control_summary"]["total"] > 47
    assert gate["control_summary"]["manual_review"] > 0
    assert gate["project_readiness_score"]["status"] == "partial"
    assert gate["release_readiness"]["status"] == "hold"


def test_not_applicable_controls_record_reasons_for_tiny_doc_change() -> None:
    gate = build_secure_production_readiness_gate(
        lifecycle_event="code_change",
        changed_files=["docs/notes/context.md"],
    )

    not_applicable = [
        item for item in gate["control_results"] if item["status"] == "not_applicable"
    ]
    assert not_applicable
    assert all(item["reason_not_applicable"] for item in not_applicable)
