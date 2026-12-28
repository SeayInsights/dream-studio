"""A TEST-CHECK file is looked for in the work order's own project, not the process's cwd.

`unrunnable_target` refused a criterion whose test file does not exist, and "exists" meant
"exists relative to wherever `ds` was started". A task for any project other than the one
the process ran from -- Fulcrum's work orders filed from the Dream Studio checkout -- was
refused for a test file that is sitting in its own repository.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.work_orders import mutations
from core.work_orders.admission import admit_task, criterion_refusal, unrunnable_target

TARGET = "tests/unit/test_only_the_project_has_this.py"
CRITERION = f"TEST-CHECK: {TARGET}"
WHY = "unused -- the criterion carries a runnable token"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "other-project"
    (root / "tests" / "unit").mkdir(parents=True)
    (root / TARGET).write_text("def test_x():\n    assert True\n", encoding="utf-8")
    return root


@pytest.fixture(autouse=True)
def _cwd_elsewhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    elsewhere = tmp_path / "somewhere-else"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)


def test_target_is_resolved_against_the_project_root(project: Path) -> None:
    assert unrunnable_target(CRITERION) == TARGET  # cwd has no such file
    assert unrunnable_target(CRITERION, project_root=project) is None


def test_a_missing_file_is_still_refused_with_a_project_root(project: Path) -> None:
    missing = "TEST-CHECK: tests/unit/test_nobody_wrote_this.py"
    assert (
        unrunnable_target(missing, project_root=project) == "tests/unit/test_nobody_wrote_this.py"
    )


def test_criterion_refusal_and_admit_task_carry_the_root(project: Path) -> None:
    assert criterion_refusal(CRITERION, why=WHY) is not None
    assert criterion_refusal(CRITERION, why=WHY, project_root=project) is None

    refused = admit_task(title="t", acceptance_criteria=CRITERION)
    assert not refused["admitted"]
    admitted = admit_task(title="t", acceptance_criteria=CRITERION, project_root=project)
    assert admitted["admitted"], admitted


def test_both_write_doors_pass_the_work_orders_project_root(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mutations, "_admission_project_root", lambda *a, **k: project)
    seen: list[Path | None] = []
    real = criterion_refusal

    def spy(*args, **kwargs):
        seen.append(kwargs.get("project_root"))
        return real(*args, **kwargs)

    monkeypatch.setattr("core.work_orders.admission.criterion_refusal", spy)
    try:
        mutations.create_task(
            work_order_id="wo-1",
            project_id="p-1",
            source_root=Path("."),
            title="A task",
            acceptance_criteria=CRITERION,
        )
    except Exception:  # noqa: BLE001 - no authority DB here; only the admission call matters
        pass
    assert seen == [project]


def test_unresolvable_project_degrades_to_the_working_directory(tmp_path: Path) -> None:
    root = mutations._admission_project_root("no-such-wo", tmp_path, tmp_path / "home")
    assert root is None
