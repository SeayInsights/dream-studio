from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from core.config.catalog import content_root
from core.skills.invocation import load_skill_content
from core.skills.queries import _load_packs, list_skills


def _make_content(root: Path) -> None:
    skill = root / "canonical" / "skills" / "sample" / "modes" / "check"
    skill.mkdir(parents=True)
    (root / "packs.yaml").write_text("packs:\n  sample:\n    modes: [check]\n", encoding="utf-8")
    (skill / "SKILL.md").write_text("Check the sample.\n", encoding="utf-8")
    (skill.parents[1] / "SKILL.md").write_text("# Sample pack\n", encoding="utf-8")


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
    assert (
        load_skill_content(specifier="sample:check", source_root=studio)["skill_content"]
        == "Read from external catalog.\n"
    )


def test_no_catalog_does_not_break_studio(monkeypatch, tmp_path: Path) -> None:
    from integrations.compiler.claude_code import synthesize_skill_frontmatter

    monkeypatch.delenv("DREAM_STUDIO_CATALOG_ROOT", raising=False)
    monkeypatch.setitem(sys.modules, "dream_catalog", None)
    assert content_root(tmp_path) is None
    assert _load_packs(tmp_path) == {}
    assert list_skills(source_root=tmp_path) == {"ok": True, "skills": []}
    assert synthesize_skill_frontmatter("ds-sample") is None
    result = load_skill_content(specifier="sample:check", source_root=tmp_path)
    assert result["ok"] is False
    assert "Unknown skill" in result["error"]


def test_studio_checkout_never_acts_as_a_catalog(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setitem(sys.modules, "dream_catalog", None)
    _make_content(tmp_path)
    assert content_root(tmp_path) is None
    assert load_skill_content(specifier="sample:check", source_root=tmp_path)["ok"] is False


def test_explicit_catalog_checkout_takes_precedence(monkeypatch, tmp_path: Path) -> None:
    external = tmp_path / "external"
    _make_content(external)
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(external))
    monkeypatch.setitem(sys.modules, "dream_catalog", None)
    assert content_root(tmp_path / "studio") == external


def test_frontmatter_uses_explicit_catalog_instead_of_studio_checkout(
    monkeypatch, tmp_path: Path
) -> None:
    from integrations.compiler.claude_code import synthesize_skill_frontmatter

    studio = tmp_path / "studio"
    external = tmp_path / "external"
    _make_content(studio)
    _make_content(external)
    (external / "packs.yaml").write_text(
        "packs:\n  sample:\n    skill: ds-sample\n    description: External catalog skill\n"
        "    modes: [check]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(external))
    monkeypatch.setitem(sys.modules, "dream_catalog", None)

    frontmatter = synthesize_skill_frontmatter("ds-sample")
    assert frontmatter is not None
    assert "External catalog skill" in frontmatter


@pytest.mark.parametrize("outside_path", ["../outside", "absolute"])
def test_catalog_skill_path_cannot_read_outside_files(
    monkeypatch, tmp_path: Path, outside_path: str
) -> None:
    from integrations.compiler.claude_code import synthesize_skill_frontmatter

    external = tmp_path / "external"
    _make_content(external)
    outside = tmp_path / "outside"
    outside_skill = outside / "modes" / "check"
    outside_skill.mkdir(parents=True)
    (outside_skill / "SKILL.md").write_text("Outside secret.\n", encoding="utf-8")
    (outside / "metadata.yml").write_text("triggers: [outside]\n", encoding="utf-8")
    bad_path = outside.as_posix() if outside_path == "absolute" else outside_path
    (external / "packs.yaml").write_text(
        "packs:\n  sample:\n    skill: ds-sample\n    description: Sample\n"
        f"    skill_path: {bad_path}\n    modes: [check]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(external))
    monkeypatch.setitem(sys.modules, "dream_catalog", None)

    loaded = load_skill_content(specifier="sample:check", source_root=tmp_path)
    listed = list_skills(source_root=tmp_path)
    assert loaded["ok"] is False and "escapes the catalog" in loaded["error"]
    assert listed["ok"] is False and "escapes the catalog" in listed["error"]
    with pytest.raises(ValueError, match="escapes the catalog"):
        synthesize_skill_frontmatter("ds-sample")


def test_explicit_catalog_checkout_must_exist(monkeypatch, tmp_path: Path) -> None:
    import pytest

    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(tmp_path / "missing"))
    with pytest.raises(FileNotFoundError, match="DREAM_STUDIO_CATALOG_ROOT"):
        content_root(tmp_path / "studio")


def test_cli_lists_modes_from_explicit_catalog_checkout(tmp_path: Path) -> None:
    external = tmp_path / "external"
    _make_content(external)
    cli = Path(__file__).resolve().parents[2] / "interfaces" / "cli" / "ds.py"
    env = {**os.environ, "DREAM_STUDIO_CATALOG_ROOT": str(external)}
    result = subprocess.run(
        [sys.executable, str(cli), "skill", "list", "--pack", "sample"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    data = json.loads(result.stdout)
    assert data["ok"] is True
    assert [skill["specifier"] for skill in data["skills"]] == ["sample:check"]


def test_compiler_and_installer_omit_catalog_content_when_absent(
    monkeypatch, tmp_path: Path
) -> None:
    import core.config.catalog as catalog
    from integrations.compiler.claude_code import compile_pack
    from integrations.installer.claude_code_installer import ClaudeCodeInstaller

    monkeypatch.setattr(catalog, "content_root", lambda _root: None)
    pack = compile_pack()
    assert "skills/ds-bootstrap/SKILL.md" not in pack["files"]
    assert "## Work Order Types" in pack["files"]["AGENTS.md"]
    assert "## Skill Routing" not in pack["files"]["AGENTS.md"]
    assert "### Command Routing" not in pack["files"]["AGENTS.md"]
    installer = ClaudeCodeInstaller(
        config_root=tmp_path / "claude",
        ds_home=tmp_path / "studio-home",
        scope="project",
        hook_mode="module",
        skip_hook_install=True,
    )
    plan = installer.plan()
    assert not any(
        "skills/ds-" in op.target.as_posix() or "/agents/" in op.target.as_posix()
        for op in plan.ops
    )


def test_compiler_can_read_external_catalog_without_installer_claiming_its_content(
    monkeypatch, tmp_path: Path
) -> None:
    import core.config.catalog as catalog
    from integrations.compiler.claude_code import compile_pack
    from integrations.installer.claude_code_installer import ClaudeCodeInstaller

    external = tmp_path / "external"
    _make_content(external)
    bootstrap = external / "canonical" / "skills" / "ds-bootstrap"
    bootstrap.mkdir()
    (bootstrap / "SKILL.md").write_text("External bootstrap.\n", encoding="utf-8")
    agents = external / "canonical" / "agents"
    agents.mkdir()
    (agents / "sample-agent.md").write_text("---\nname: sample-agent\n---\nExternal agent.\n")
    monkeypatch.setattr(catalog, "content_root", lambda _root: external)

    pack = compile_pack()
    assert pack["files"]["skills/ds-bootstrap/SKILL.md"] == "External bootstrap.\n"
    installer = ClaudeCodeInstaller(
        config_root=tmp_path / "claude",
        ds_home=tmp_path / "studio-home",
        scope="project",
        hook_mode="module",
        skip_hook_install=True,
    )
    plan = installer.plan()
    targets = {op.target.as_posix() for op in plan.ops}
    assert not any("/skills/" in path or "/agents/" in path for path in targets)
    projection = next(op.source_content for op in plan.ops if op.target.name == "AGENTS.md")
    assert "ds-sample" not in projection


def test_no_catalog_does_not_prune_prior_managed_skills(monkeypatch, tmp_path: Path) -> None:
    import core.config.catalog as catalog
    from integrations.installer.claude_code_installer import ClaudeCodeInstaller
    from integrations.manifest import write_manifest

    monkeypatch.setattr(catalog, "content_root", lambda _root: None)
    config_root = tmp_path / "claude"
    old_skill = config_root / "skills" / "ds-sample" / "SKILL.md"
    old_skill.parent.mkdir(parents=True)
    old_skill.write_text("Previously installed skill.\n", encoding="utf-8")
    ds_home = tmp_path / "studio-home"
    write_manifest(
        "claude_code",
        {"files": [{"path": str(old_skill), "operation": "create"}]},
        ds_home,
        config_root,
    )
    installer = ClaudeCodeInstaller(
        config_root=config_root,
        ds_home=ds_home,
        scope="project",
        hook_mode="module",
        skip_hook_install=True,
    )
    assert not any(op.op == "delete" and op.target == old_skill for op in installer.plan().ops)
