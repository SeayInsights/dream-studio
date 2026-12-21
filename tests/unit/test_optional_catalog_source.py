from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType

from core.config.catalog import content_root
from core.skills.invocation import load_skill_content
from core.skills.queries import _load_packs


def _make_content(root: Path) -> None:
    skill = root / "canonical" / "skills" / "sample" / "modes" / "check"
    skill.mkdir(parents=True)
    (root / "packs.yaml").write_text(
        "packs:\n  sample:\n    modes: [check]\n", encoding="utf-8"
    )
    (skill / "SKILL.md").write_text("Check the sample.\n", encoding="utf-8")


def test_uses_external_catalog_when_installed(monkeypatch, tmp_path: Path) -> None:
    studio = tmp_path / "studio"
    external = tmp_path / "external"
    _make_content(studio)
    _make_content(external)
    (external / "canonical/skills/sample/modes/check/SKILL.md").write_text(
        "Read from external catalog.\n", encoding="utf-8"
    )
    package = ModuleType("dream_catalog")
    package.__path__ = []
    module = ModuleType("dream_catalog.catalog")
    module.catalog_root = lambda: external
    monkeypatch.setitem(sys.modules, "dream_catalog", package)
    monkeypatch.setitem(sys.modules, "dream_catalog.catalog", module)

    assert content_root(studio) == external
    assert _load_packs(studio)["packs"]["sample"]["modes"] == ["check"]
    assert load_skill_content(specifier="sample:check", source_root=studio)[
        "skill_content"
    ] == "Read from external catalog.\n"


def test_no_catalog_does_not_break_studio(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setitem(sys.modules, "dream_catalog", None)
    assert content_root(tmp_path) is None
    assert _load_packs(tmp_path) == {}
    result = load_skill_content(specifier="sample:check", source_root=tmp_path)
    assert result["ok"] is False
    assert "Unknown skill" in result["error"]


def test_checkout_fallback_during_migration(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setitem(sys.modules, "dream_catalog", None)
    _make_content(tmp_path)
    assert content_root(tmp_path) == tmp_path
    assert load_skill_content(specifier="sample:check", source_root=tmp_path)[
        "skill_content"
    ] == "Check the sample.\n"
