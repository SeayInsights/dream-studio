"""Phase 14B product-readiness baseline guardrails."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_product_readiness_doc_documents_commands_warnings_and_risks():
    doc = _read(REPO_ROOT / "docs" / "operations" / "product-readiness.md").lower()

    for phrase in [
        "product-readiness",
        "runtime_state_hash_guard.py",
        "phase15_verify",
        "phase15_full_suite",
        "not a replacement for hash-guarded",
        "docker is optional",
        "enterprise remains adjacent",
        "missing temp session root warning",
        "requestsdependencywarning",
        "coverage warning for absent retired `hooks/lib`",
        "statsmodels",
        "dreamstudio_enterprise_key",
        "observed schema version",
        "must not hard-code one operator machine's historical schema skew",
        "enterprise aggregate/redacted input package schema",
        "not implemented by this baseline",
        "code-history-impact-guardrail.md",
        "lint-format-baseline-policy.md",
    ]:
        assert phrase in doc


def test_dev_script_exposes_narrow_product_readiness_target():
    dev_script = _read(REPO_ROOT / "scripts" / "dev.ps1")

    assert "product-readiness" in dev_script
    assert "test_product_readiness_baseline.py" in dev_script

    match = re.search(
        r'(?ms)^\s+"product-readiness"\s*\{\s*(?P<body>.*?)^\s*\}',
        dev_script,
    )
    assert match is not None
    body = match.group("body")

    assert "tests/unit/test_product_readiness_baseline.py" in body
    assert "runtime_state_hash_guard.py" not in body
    assert "docker-runtime-check" not in body
    assert '"tests/"' not in body
    assert "dream-studio-enterprise" not in body


def test_studio_does_not_publish_agent_and_skill_plugin():
    """Agent and skill distribution belongs to the independent catalog repo."""
    assert not (REPO_ROOT / ".claude-plugin" / "marketplace.json").exists()
    assert not (REPO_ROOT / ".claude-plugin" / "plugin.json").exists()
    assert not (REPO_ROOT / "dist" / "plugin").exists()


def test_docker_and_enterprise_remain_non_authoritative_and_excluded():
    docker_doc = _read(REPO_ROOT / "docs" / "operations" / "docker-clean-room.md").lower()
    enterprise_contract = _read(
        REPO_ROOT / "docs" / "contracts" / "enterprise-aggregation-contract.md"
    ).lower()
    readiness_doc = _read(REPO_ROOT / "docs" / "operations" / "product-readiness.md").lower()
    dev_script = _read(REPO_ROOT / "scripts" / "dev.ps1")

    assert "optional validation harness" in docker_doc
    assert "not a runtime authority" in docker_doc
    assert "optional derived consumers" in enterprise_contract
    assert "not normal main validation" in enterprise_contract
    assert "enterprise remains adjacent" in readiness_doc
    assert "dream-studio-enterprise" not in dev_script
    assert "tests/test_ml.py" not in dev_script.replace("\\", "/")


def test_phase15_readiness_risks_are_documented_not_implemented():
    readiness_doc = _read(REPO_ROOT / "docs" / "operations" / "product-readiness.md").lower()
    enterprise_contract = _read(
        REPO_ROOT / "docs" / "contracts" / "enterprise-aggregation-contract.md"
    ).lower()
    local_runtime_doc = _read(REPO_ROOT / "docs" / "operations" / "local-runtime.md").lower()

    for phrase in [
        "read-only guards",
        "record the observed schema version in local evidence",
        "not implemented by this baseline",
        "must not be treated as a main runtime dependency",
    ]:
        assert phrase in readiness_doc

    assert "phase 13b adds no schema migrations" in enterprise_contract
    assert "blocked_newer_than_code" in local_runtime_doc
