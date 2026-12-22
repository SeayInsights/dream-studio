"""Skill rule scanners resolve external content explicitly."""

from __future__ import annotations

from pathlib import Path

import pytest

from core.skills.audit.rules_scanner_shared import _skill_dir
from core.skills.audit.rules_scanner_core import RulesScanner


def test_rule_scanner_refuses_missing_catalog(monkeypatch) -> None:
    monkeypatch.setattr("core.config.catalog.content_root", lambda _root: None)
    with pytest.raises(FileNotFoundError, match="optional agent and skill catalog"):
        _skill_dir("database-compliance")


@pytest.mark.parametrize(
    ("skill_id", "relative"),
    [
        ("database-compliance", "security/modes/comply/privacy"),
        ("security", "security/modes/review"),
        ("backend-api", "fullstack/modes/backend"),
        ("frontend-ux", "fullstack/modes/frontend"),
    ],
)
def test_rule_scanner_uses_catalog_aliases(
    monkeypatch, tmp_path: Path, skill_id: str, relative: str
) -> None:
    target = tmp_path / "canonical" / "skills" / relative
    target.mkdir(parents=True)
    (target / "rules.yml").write_text("rules: []\n", encoding="utf-8")
    monkeypatch.setattr("core.config.catalog.content_root", lambda _root: tmp_path)
    assert _skill_dir(skill_id) == target


def test_generic_rule_scan_uses_supplied_catalog_content(monkeypatch, tmp_path: Path) -> None:
    mode = tmp_path / "catalog" / "canonical" / "skills" / "sample-pack" / "modes" / "sample"
    mode.mkdir(parents=True)
    (mode / "rules.yml").write_text(
        "rules:\n"
        "  - id: sample-001\n"
        "    severity: high\n"
        "    applies_to:\n      languages: [python]\n      file_types: ['.py']\n"
        "    triggers: ['Avoid dynamic evaluation']\n"
        "    detection:\n      type: static\n      static:\n        notes: '`eval(` → FIRE'\n",
        encoding="utf-8",
    )
    project = tmp_path / "project"
    project.mkdir()
    (project / "unsafe.py").write_text("value = eval('1')\n", encoding="utf-8")
    monkeypatch.setattr("core.config.catalog.content_root", lambda _root: tmp_path / "catalog")

    result = RulesScanner("sample").scan(project, {})
    assert result.files_scanned == 1
    assert any(finding["rule_id"] == "sample-001" for finding in result.findings)
