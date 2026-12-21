"""Skill rule scanners resolve external content explicitly."""

from __future__ import annotations

from pathlib import Path

import pytest

from core.skills.audit.rules_scanner_shared import _skill_dir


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
