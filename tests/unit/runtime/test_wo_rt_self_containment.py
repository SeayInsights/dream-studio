"""Tests: `ds work-order next <project_id>` delegates to get_next_work_order."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch


def test_work_order_next_cli_delegates_to_query(tmp_path: Path) -> None:
    """ds work-order next calls get_next_work_order with the given project_id."""
    called_with: dict = {}

    def fake_get_next(*, project_id, source_root, dream_studio_home):
        called_with["project_id"] = project_id
        return {"ok": True, "work_order": None, "message": "No open work orders"}

    repo_root = Path(__file__).resolve().parents[3]

    with patch("core.projects.queries.get_next_work_order", fake_get_next):
        from interfaces.cli.commands.work_order import _work_order_next

        result = _work_order_next(
            project_id="test-proj-id",
            source_root=repo_root,
            dream_studio_home=None,
        )

    assert called_with["project_id"] == "test-proj-id"
    assert result == 0
