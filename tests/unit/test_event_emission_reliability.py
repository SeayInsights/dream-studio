"""Phase 5.3A — Event emission reliability tests.

Proves:
1. CanonicalEventEnvelope default severity is "info"
2. Explicit severity values are accepted
3. Invalid severity still rejected by EventValidator schema
4. EventValidator allowed severity includes "info"
5. Security event types are registered in the canonical taxonomy
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

pytestmark = pytest.mark.runtime_reliability


# ── EV-1: Severity enum fix ─────────────────────────────────────────────────


class TestSeverityEnumFix:
    """Verify "info" is now accepted and all other values still work."""

    @pytest.fixture()
    def validator(self):
        from core.validation.event_validator import EventValidator

        taxonomy = "docs/canonical/event_taxonomy_v1.json"
        schema = "docs/canonical/canonical_event_v1_schema.json"
        assert Path(taxonomy).exists() and Path(schema).exists(), "Canonical files not found"
        return EventValidator(taxonomy, schema)

    def _make_event(self, severity: str) -> dict:
        return {
            "event_id": "00000000-0000-0000-0000-000000000001",
            "event_type": "security.scan.completed",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "trace": {"project_id": "test"},
            "severity": severity,
            "payload": {},
        }

    def test_info_severity_accepted(self, validator):
        result = validator.validate(self._make_event("info"))
        assert result.is_valid, f"Expected 'info' to be valid, got errors: {result.errors}"

    def test_low_severity_accepted(self, validator):
        result = validator.validate(self._make_event("low"))
        assert result.is_valid

    def test_medium_severity_accepted(self, validator):
        result = validator.validate(self._make_event("medium"))
        assert result.is_valid

    def test_high_severity_accepted(self, validator):
        result = validator.validate(self._make_event("high"))
        assert result.is_valid

    def test_critical_severity_accepted(self, validator):
        result = validator.validate(self._make_event("critical"))
        assert result.is_valid

    def test_invalid_severity_rejected(self, validator):
        result = validator.validate(self._make_event("warning"))
        assert not result.is_valid
        assert any("severity" in e.lower() for e in result.errors)

    def test_bogus_severity_rejected(self, validator):
        result = validator.validate(self._make_event("EXTREME"))
        assert not result.is_valid


class TestEmitEventDefaultSeverity:
    """Verify spool write_envelopes uses 'info' severity by default (Slice 3)."""

    def test_default_severity_succeeds(self):
        from canonical.events.envelope import CanonicalEventEnvelope

        env = CanonicalEventEnvelope(
            event_type="test.event.fired",
            session_id=None,
            payload={"key": "value"},
            confidence="unavailable",
            project_id=None,
        )
        assert env.severity == "info"

    def test_explicit_low_severity_succeeds(self):
        from canonical.events.envelope import CanonicalEventEnvelope

        env = CanonicalEventEnvelope(
            event_type="test.event.fired",
            session_id=None,
            payload={"key": "value"},
            severity="low",
            confidence="unavailable",
            project_id=None,
        )
        assert env.severity == "low"


# ── Taxonomy additions ───────────────────────────────────────────────────────


class TestTaxonomySecurityTypes:
    """Verify security event types are registered in taxonomy."""

    @pytest.fixture()
    def taxonomy(self):
        path = Path("docs/canonical/event_taxonomy_v1.json")
        assert path.exists(), "Taxonomy not found"
        with open(path) as f:
            return json.load(f)

    def test_scan_started_registered(self, taxonomy):
        security_types = taxonomy["allowed_event_types"]["security"]
        assert "security.scan.started" in security_types

    def test_scan_completed_registered(self, taxonomy):
        security_types = taxonomy["allowed_event_types"]["security"]
        assert "security.scan.completed" in security_types

    def test_scan_failed_registered(self, taxonomy):
        security_types = taxonomy["allowed_event_types"]["security"]
        assert "security.scan.failed" in security_types

    def test_finding_detected_registered(self, taxonomy):
        security_types = taxonomy["allowed_event_types"]["security"]
        assert "security.finding.detected" in security_types

    def test_finding_created_still_registered(self, taxonomy):
        security_types = taxonomy["allowed_event_types"]["security"]
        assert "security.finding.created" in security_types


# ── Schema severity enum ────────────────────────────────────────────────────


class TestSchemaIncludesInfo:
    """Verify the JSON schema allows 'info' severity."""

    def test_schema_enum_includes_info(self):
        path = Path("docs/canonical/canonical_event_v1_schema.json")
        assert path.exists(), "Schema not found"
        with open(path) as f:
            schema = json.load(f)
        allowed = schema["properties"]["severity"]["enum"]
        assert "info" in allowed
        assert "low" in allowed
        assert "medium" in allowed
        assert "high" in allowed
        assert "critical" in allowed
