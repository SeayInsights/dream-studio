from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType


from core.config.catalog import content_root
from core.skills.invocation import load_skill_content
from core.skills.queries import _load_packs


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


def test_explicit_catalog_checkout_must_exist(monkeypatch, tmp_path: Path) -> None:
    import pytest

    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(tmp_path / "missing"))
    with pytest.raises(FileNotFoundError, match="DREAM_STUDIO_CATALOG_ROOT"):
        content_root(tmp_path / "studio")


def test_studio_cli_has_no_skill_command_even_with_external_catalog(tmp_path: Path) -> None:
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
        check=False,
    )
    assert result.returncode == 2
    assert "invalid choice: 'skill'" in result.stderr
