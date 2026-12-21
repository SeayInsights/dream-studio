"""Skill completion resolves optional catalog modes from its manifest."""

from pathlib import Path

from control.skills.completion import locate_skill_dir


def test_new_catalog_pack_resolves_without_a_studio_path_table(tmp_path: Path, monkeypatch) -> None:
    catalog = tmp_path / "catalog"
    mode = catalog / "canonical" / "skills" / "data-analysis" / "modes" / "analysis"
    mode.mkdir(parents=True)
    (mode / "SKILL.md").write_text("# Analysis\n", encoding="utf-8")
    (catalog / "packs.yaml").write_text(
        "packs:\n  data-analysis:\n    skill: data-analysis\n    modes: [analysis]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(catalog))

    assert locate_skill_dir("ds-data-analysis", "analysis", tmp_path / "plugin") == mode
    assert locate_skill_dir("ds-data-analysis", "missing", tmp_path / "plugin") is None


def test_projected_plugin_mode_resolves_without_catalog(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DREAM_STUDIO_CATALOG_ROOT", raising=False)
    monkeypatch.setattr("control.skills.completion.content_root", lambda _root: None)
    mode = tmp_path / "plugin" / "skills" / "ds-data-analysis" / "modes" / "analysis"
    mode.mkdir(parents=True)
    (mode / "SKILL.md").write_text("# Analysis\n", encoding="utf-8")

    assert locate_skill_dir("ds-data-analysis", "analysis", tmp_path / "plugin") == mode
