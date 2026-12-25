"""Dream Studio owns harness policy and consumes optional catalog content."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_studio_does_not_bundle_workflow_templates() -> None:
    assert not (ROOT / "canonical" / "workflows").exists()
    assert (ROOT / "canonical" / "policies" / "pre-push.yaml").is_file()


def test_agent_and_skill_source_is_not_bundled() -> None:
    assert not list((ROOT / "canonical" / "skills").rglob("SKILL.md"))
    assert not list((ROOT / "canonical" / "agents").glob("*.md"))
    assert not (ROOT / "packs.yaml").exists()
    assert not (ROOT / "dist" / "plugin").exists()


def test_legacy_root_content_directories_are_absent() -> None:
    assert not (ROOT / "skills").exists()
    assert not (ROOT / "agents").exists()
    assert not (ROOT / "workflows").exists()
