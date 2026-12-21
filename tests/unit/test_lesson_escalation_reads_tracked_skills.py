"""Lesson escalation resolves names from the attached catalog, when present."""

from __future__ import annotations

import pytest

import core.event_store.studio_db as studio_db
from core.learning.lesson_threshold import (
    _known_skills,
    get_escalation_candidates,
)


@pytest.fixture
def catalog_root(tmp_path, monkeypatch):
    catalog = tmp_path / "catalog"
    skills = catalog / "canonical" / "skills"
    (skills / "quality" / "modes" / "debug").mkdir(parents=True)
    (skills / "core" / "modes" / "review").mkdir(parents=True)
    (skills / "__pycache__").mkdir()
    (catalog / "packs.yaml").write_text("schema_version: 2\npacks: {}\n", encoding="utf-8")
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(catalog))
    return catalog


def test_known_skills_reads_the_attached_catalog(catalog_root):
    names = _known_skills()
    assert "quality" in names, "pack names are missing"
    assert "debug" in names, "mode names are missing, and a lesson's source records the mode"
    assert "review" in names


def test_known_skills_excludes_build_artifacts(catalog_root):
    """The old read returned {'__pycache__'} and nothing else."""
    names = _known_skills()
    assert "__pycache__" not in names
    assert not any(n.startswith(("_", ".")) for n in names)


def test_no_catalog_has_no_known_skills(monkeypatch):
    monkeypatch.setattr("core.config.catalog.content_root", lambda _root: None)
    assert _known_skills() == set()


def _fake_pending(monkeypatch, rows):
    monkeypatch.setattr(studio_db, "get_pending_lessons", lambda **kwargs: rows)


def test_a_declared_skill_id_is_used_verbatim(monkeypatch):
    """raw_lessons carries skill_id; guessing from prose when it is set is needless."""
    _fake_pending(
        monkeypatch,
        [
            {"lesson_id": f"L-{i}", "source": "unrelated prose", "skill_id": "debug"}
            for i in range(3)
        ],
    )
    candidates = get_escalation_candidates(threshold=3)
    assert [c["skill"] for c in candidates] == ["debug"]
    assert candidates[0]["lesson_count"] == 3


def test_the_source_field_still_resolves_when_skill_id_is_absent(monkeypatch, catalog_root):
    _fake_pending(
        monkeypatch,
        [{"lesson_id": f"L-{i}", "source": "review", "skill_id": None} for i in range(4)],
    )
    candidates = get_escalation_candidates(threshold=3)
    assert [c["skill"] for c in candidates] == ["review"]


def test_below_threshold_does_not_escalate(monkeypatch):
    _fake_pending(monkeypatch, [{"lesson_id": "L-1", "source": "review", "skill_id": "review"}])
    assert get_escalation_candidates(threshold=3) == []


def test_an_unreadable_authority_escalates_nothing_rather_than_raising(monkeypatch):
    def _boom(**kwargs):
        raise RuntimeError("authority unavailable")

    monkeypatch.setattr(studio_db, "get_pending_lessons", _boom)
    assert get_escalation_candidates() == []
