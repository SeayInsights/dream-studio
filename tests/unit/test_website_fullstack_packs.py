"""The skill CLI reads the independently installed catalog when one is attached."""

from __future__ import annotations

import json

import pytest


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
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "spool"))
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
def test_skill_invoke_reads_attached_catalog(catalog, specifier, capsys):
    from interfaces.cli.ds import main

    assert main(["skill", "invoke", specifier]) == 0
    output = capsys.readouterr().out
    assert f"# {specifier}" in output
    assert f"Skill: {specifier}" in output
    assert "Invocation recorded." in output


def test_skill_list_shows_attached_catalog_modes(catalog, capsys):
    from interfaces.cli.ds import main

    assert main(["skill", "list"]) == 0
    data = json.loads(capsys.readouterr().out)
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


def test_skill_list_without_catalog_is_empty(tmp_path, monkeypatch, capsys):
    from interfaces.cli.ds import main
    from core.skills import queries

    monkeypatch.setattr(queries, "content_root", lambda _root: None)
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(tmp_path / "home"))
    assert main(["skill", "list"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["skills"] == []
