"""Fires-test for `a-scaffolded-test-stub-cannot-outlive-its-task`.

``test_no_scaffolded_stub_survives`` passes on a clean repository, so by itself it cannot be told
from a test that asserts nothing. This plants a stub written by the real scaffolder inside a
throwaway ``tests`` tree, points the guard's own repository-wide test at that tree, and requires
that test to FAIL naming the stub.
"""

from __future__ import annotations

import pytest

from core.work_orders.task_scaffold import scaffold_failing_test
from tests.unit import test_no_scaffolded_stub_survives as guard


def test_the_repository_wide_guard_fails_when_a_stub_is_planted(tmp_path, monkeypatch):
    scaffold_failing_test("tests/unit/test_planted_stub.py", title="A planted task", root=tmp_path)
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)

    with pytest.raises(AssertionError, match=r"unit/test_planted_stub\.py"):
        guard.test_no_test_file_in_the_repository_holds_an_unreplaced_scaffold_stub()


def test_the_repository_wide_guard_passes_once_the_stub_is_replaced(tmp_path, monkeypatch):
    """Negative control: the failure above is the stub's doing."""
    scaffold_failing_test("tests/unit/test_planted_stub.py", title="A planted task", root=tmp_path)
    (tmp_path / "tests" / "unit" / "test_planted_stub.py").write_text(
        "def test_it():\n    assert True\n", encoding="utf-8"
    )
    monkeypatch.setattr(guard, "REPO_ROOT", tmp_path)

    guard.test_no_test_file_in_the_repository_holds_an_unreplaced_scaffold_stub()
