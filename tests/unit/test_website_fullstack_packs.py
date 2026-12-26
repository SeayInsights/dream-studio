"""Skill content and the mode listing read the independently installed catalog."""

from __future__ import annotations

import pytest

from core.skills.invocation import load_skill_content
from core.skills.queries import list_skills


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    root = tmp_path / "catalog"
    packs = {
        "website": ("discover", "critique", "page"),
        "fullstack": ("frontend", "backend", "integrate"),
        "setup": ("wizard", "status", "jit"),
    }
    lines = ["schema_version: 2", "packs:"]
    for pack, modes in packs.items():
        lines.extend((f"  {pack}:", f"    skill: ds-{pack}", f"    modes: [{', '.join(modes)}]"))
        for mode in modes:
            skill = root / "canonical" / "skills" / pack / "modes" / mode / "SKILL.md"
            skill.parent.mkdir(parents=True, exist_ok=True)
            skill.write_text(f"# {pack}:{mode}\n", encoding="utf-8")
    (root / "packs.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(root))
    return root


@pytest.mark.parametrize(
    "specifier",
    (
        "website:discover",
        "website:critique",
        "fullstack:frontend",
        "fullstack:backend",
        "fullstack:integrate",
        "setup:wizard",
        "setup:status",
        "setup:jit",
    ),
)
def test_skill_content_reads_attached_catalog(catalog, tmp_path, specifier):
    result = load_skill_content(specifier=specifier, source_root=tmp_path)

    assert result["ok"] is True
    assert result["skill_content"] == f"# {specifier}\n"


def test_skill_listing_shows_attached_catalog_modes(catalog, tmp_path):
    data = list_skills(source_root=tmp_path)

    specifiers = {skill["specifier"] for skill in data["skills"]}
    assert {
        "website:discover",
        "website:critique",
        "website:page",
        "fullstack:frontend",
        "fullstack:backend",
        "fullstack:integrate",
        "setup:wizard",
        "setup:status",
        "setup:jit",
    } <= specifiers
