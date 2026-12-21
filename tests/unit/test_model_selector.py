"""Tests for control/execution/models/selector.py — get_model_for_skill() frontmatter lookup."""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from control.execution.models.selector import (  # noqa: E402
    get_model_for_skill,
    _read_model_tier,
    _resolve_skill_md,
)


@pytest.fixture
def catalog_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A minimal optional catalog, independent of private source at test time."""
    root = tmp_path / "catalog"
    (root / "canonical" / "skills" / "core" / "modes" / "think").mkdir(parents=True)
    (root / "canonical" / "skills" / "core" / "modes" / "explain").mkdir(parents=True)
    (root / "packs.yaml").write_text("packs: {}\n", encoding="utf-8")
    for mode, tier in (("think", "opus"), ("explain", "haiku")):
        path = root / "canonical" / "skills" / "core" / "modes" / mode / "SKILL.md"
        path.write_text(f"---\nmodel_tier: {tier}\n---\n# {mode}\n", encoding="utf-8")
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(root))
    return root


class TestGetModelForSkill:
    def test_reads_tier_from_optional_catalog(self, catalog_fixture: Path) -> None:
        assert get_model_for_skill("ds-core think") == "opus"
        assert get_model_for_skill("ds-core explain") == "haiku"

    def test_unknown_skill_uses_validated_default(self, catalog_fixture: Path) -> None:
        assert get_model_for_skill("nonexistent-skill") == "sonnet"
        assert get_model_for_skill("nonexistent", default="haiku") == "haiku"
        assert get_model_for_skill("nonexistent", default="gpt-4") == "sonnet"

    def test_absent_catalog_uses_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("control.execution.models.selector._plugin_root_cached", lambda: None)
        assert get_model_for_skill("ds-core think") == "sonnet"


class TestReadModelTier:
    """Unit tests for _read_model_tier using temp files."""

    def test_reads_tier_from_frontmatter(self, tmp_path: Path) -> None:
        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text(textwrap.dedent("""\
            ---
            name: test-skill
            model_tier: opus
            description: A test skill
            ---
            # Content
        """))
        assert _read_model_tier(skill_md) == "opus"

    def test_missing_model_tier_returns_none(self, tmp_path: Path) -> None:
        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text(textwrap.dedent("""\
            ---
            name: test-skill
            description: No tier declared
            ---
            # Content
        """))
        assert _read_model_tier(skill_md) is None

    def test_invalid_tier_returns_none(self, tmp_path: Path) -> None:
        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text(textwrap.dedent("""\
            ---
            name: test-skill
            model_tier: gpt-4-turbo
            description: Invalid tier value
            ---
            # Content
        """))
        assert _read_model_tier(skill_md) is None

    def test_no_frontmatter_returns_none(self, tmp_path: Path) -> None:
        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text("# Just markdown, no frontmatter\n")
        assert _read_model_tier(skill_md) is None

    def test_nonexistent_file_returns_none(self, tmp_path: Path) -> None:
        assert _read_model_tier(tmp_path / "nonexistent.md") is None

    def test_handles_bom(self, tmp_path: Path) -> None:
        skill_md = tmp_path / "SKILL.md"
        skill_md.write_bytes(b"\xef\xbb\xbf---\nname: test\nmodel_tier: haiku\n---\n")
        assert _read_model_tier(skill_md) == "haiku"


class TestResolveSkillMd:
    """Tests for skill specifier resolution."""

    def test_full_specifier(self, catalog_fixture: Path) -> None:
        result = _resolve_skill_md("ds-core think")
        assert result is not None
        assert result.is_file()
        assert "think" in str(result)

    def test_without_prefix(self, catalog_fixture: Path) -> None:
        result = _resolve_skill_md("core think")
        assert result is not None
        assert result.is_file()

    def test_mode_only(self, catalog_fixture: Path) -> None:
        result = _resolve_skill_md("think")
        assert result is not None
        assert result.is_file()

    def test_nonexistent_returns_none(self, catalog_fixture: Path) -> None:
        assert _resolve_skill_md("nonexistent-pack nonexistent-mode") is None
