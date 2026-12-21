"""Reviewer cards are optional external content for Dream Studio."""

from __future__ import annotations

from pathlib import Path

from integrations.compiler import reviewers


def test_reviewers_are_optional_without_catalog(monkeypatch) -> None:
    monkeypatch.setattr("core.config.catalog.content_root", lambda _root: None)
    assert reviewers.reviewer_files() == []
    assert reviewers.reviewer_for_seat("Finding integrity") is None


def test_reviewers_read_external_catalog(monkeypatch, tmp_path: Path) -> None:
    agents = tmp_path / "canonical" / "agents"
    agents.mkdir(parents=True)
    card = agents / "review-finding-integrity.md"
    card.write_text("---\nname: review-finding-integrity\n---\n", encoding="utf-8")
    monkeypatch.setattr("core.config.catalog.content_root", lambda _root: tmp_path)

    assert reviewers.reviewer_files() == [card]
    assert reviewers.reviewer_for_seat("Finding integrity") == card.stem
    assert reviewers.resolve_agent_names([card.stem]) == [card]
