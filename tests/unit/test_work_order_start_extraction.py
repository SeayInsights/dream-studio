"""Direct-call tests for the A2 split of `_work_order_start` into three
pure functions in `core.work_orders.start`."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.config.sqlite_bootstrap import bootstrap_database

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-05-20T00:00:00+00:00"
WO_ID = "wo-test-1234-5678-90ab-cdef-12345678"
UI_WO_ID = "wo-test-ui12-3456-78ab-cdef-12345678"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    target = tmp_path / "studio.db"
    target.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_database(target)
    # Seed a UI-typed work order and a non-UI work order.
    conn = sqlite3.connect(str(target))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        ("p1", "Test Project", "", "active", NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, status,"
        " work_order_type, created_at, updated_at)"
        " VALUES (?, ?, NULL, ?, '', 'created', 'api_endpoint', ?, ?)",
        (WO_ID, "p1", "Backend WO", NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, status,"
        " work_order_type, created_at, updated_at)"
        " VALUES (?, ?, NULL, ?, '', 'created', 'ui_page', ?, ?)",
        (UI_WO_ID, "p1", "UI WO", NOW, NOW),
    )
    conn.commit()
    conn.close()
    return target


def _table_less_db(path: Path) -> Path:
    """A database that exists but holds no artifact table.

    The artifact writer opens an existing database and never creates one (a mistyped
    db_path must not bring a new empty database into being), so the file is made here.
    """
    sqlite3.connect(str(path)).close()
    return path


@pytest.fixture
def patched_paths(db_path: Path, tmp_path: Path):
    fake = MagicMock()
    fake.sqlite_path = db_path
    fake.source_root = REPO_ROOT
    fake.dream_studio_home = tmp_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths", return_value=fake):
        yield fake


# ── read_work_order_brief ─────────────────────────────────────────────────────


def test_read_work_order_brief_returns_full_dict(patched_paths, tmp_path: Path) -> None:
    from core.work_orders.start import read_work_order_brief

    result = read_work_order_brief(
        work_order_id=WO_ID,
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is True
    assert result["work_order_id"] == WO_ID
    assert result["title"] == "Backend WO"
    assert result["type_id"] == "api_endpoint"
    assert result["project_id"] == "p1"
    assert result["project_name"] == "Test Project"
    assert result["pending_tasks"] == []
    assert result["brief_warning"] is False  # non-UI type
    assert result["brief_locked"] is None
    assert result["blocking_milestone_count"] == 0


def test_read_work_order_brief_flags_warning_for_ui_without_brief(
    patched_paths, tmp_path: Path
) -> None:
    from core.work_orders.start import read_work_order_brief

    result = read_work_order_brief(
        work_order_id=UI_WO_ID,
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is True
    assert result["brief_warning"] is True
    assert result["brief_locked"] is None


def test_read_work_order_brief_unknown_returns_error(patched_paths, tmp_path: Path) -> None:
    from core.work_orders.start import read_work_order_brief

    result = read_work_order_brief(
        work_order_id="nope",
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
    )
    assert result["ok"] is False
    assert "not found" in result["error"]


# ── write_work_order_context ──────────────────────────────────────────────────


def test_write_work_order_context_stores_artifact_without_disk_file(
    patched_paths, db_path: Path, tmp_path: Path
) -> None:
    from core.work_orders.start import read_work_order_brief, write_work_order_context
    from core.work_orders.artifacts import get_wo_artifact

    brief = read_work_order_brief(
        work_order_id=WO_ID,
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
    )
    planning_root = tmp_path / ".planning"
    context_path = write_work_order_context(
        brief, planning_root=planning_root, now=NOW, db_path=db_path
    )

    assert context_path is None
    assert not planning_root.exists()
    content = get_wo_artifact(WO_ID, "context", db_path=db_path)
    assert "# Work Order: Backend WO" in content
    assert "DREAM STUDIO WORK ORDER" in content
    assert NOW in content


def test_write_work_order_context_renders_brief_warning_for_ui_no_brief(
    patched_paths, db_path: Path, tmp_path: Path
) -> None:
    from core.work_orders.start import read_work_order_brief, write_work_order_context
    from core.work_orders.artifacts import get_wo_artifact

    brief = read_work_order_brief(
        work_order_id=UI_WO_ID,
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
    )
    assert (
        write_work_order_context(
            brief,
            planning_root=tmp_path / ".planning",
            now=NOW,
            db_path=db_path,
        )
        is None
    )
    content = get_wo_artifact(UI_WO_ID, "context", db_path=db_path)
    assert "WARNING" in content
    assert "website:discover" in content


def test_write_work_order_context_names_supported_cli_commands(
    patched_paths, db_path: Path, tmp_path: Path
) -> None:
    from core.work_orders.start import read_work_order_brief, write_work_order_context
    from core.work_orders.artifacts import get_wo_artifact

    brief = read_work_order_brief(
        work_order_id=WO_ID,
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
    )
    assert (
        write_work_order_context(
            brief,
            planning_root=tmp_path / ".planning",
            now=NOW,
            db_path=db_path,
        )
        is None
    )
    content = get_wo_artifact(WO_ID, "context", db_path=db_path)
    assert "ds work-order task-done" in content
    assert "ds work-order close" in content
    assert "ds-workorder:execute" not in content


def test_write_work_order_context_fails_closed_without_artifact_table(
    patched_paths, tmp_path: Path
) -> None:
    from core.work_orders.start import read_work_order_brief, write_work_order_context

    brief = read_work_order_brief(
        work_order_id=WO_ID,
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
    )
    planning_root = tmp_path / ".planning"
    with pytest.raises(RuntimeError, match="artifact table is missing"):
        write_work_order_context(
            brief,
            planning_root=planning_root,
            now=NOW,
            db_path=_table_less_db(tmp_path / "no-table.db"),
        )
    assert not planning_root.exists()


def test_write_work_order_context_rejects_failed_brief(tmp_path: Path) -> None:
    from core.work_orders.start import write_work_order_context

    with pytest.raises(ValueError):
        write_work_order_context(
            {"ok": False, "error": "boom"},
            planning_root=tmp_path / ".planning",
        )


# ── start_work_order ──────────────────────────────────────────────────────────


def test_start_work_order_succeeds_for_non_ui_type(patched_paths, tmp_path: Path) -> None:
    from core.work_orders.start import start_work_order

    result = start_work_order(
        work_order_id=WO_ID,
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
        planning_root=tmp_path / ".planning",
    )
    assert result["ok"] is True
    assert result["work_order_id"] == WO_ID
    # WO-FILESDB-C2: context is stored in the authority (context_path None), not on disk.
    assert result["context_in_authority"] is True
    assert result["context_path"] is None
    assert list((tmp_path / ".planning").rglob("context.md")) == []


def test_start_work_order_blocks_ui_without_brief_unless_accepted(
    patched_paths, tmp_path: Path
) -> None:
    from core.work_orders.start import start_work_order

    blocked = start_work_order(
        work_order_id=UI_WO_ID,
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
        planning_root=tmp_path / ".planning",
    )
    assert blocked["ok"] is False
    assert blocked.get("requires_brief_confirmation") is True

    accepted = start_work_order(
        work_order_id=UI_WO_ID,
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
        planning_root=tmp_path / ".planning",
        accept_no_brief=True,
    )
    assert accepted["ok"] is True


def test_start_work_order_allows_out_of_milestone_order_and_reports_it(
    patched_paths, db_path: Path, tmp_path: Path
) -> None:
    from core.work_orders.start import start_work_order

    # Add two milestones with order_index 0 and 1, and an open WO in milestone 0.
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO business_milestones"
        " (milestone_id, project_id, title, description, status, order_index, created_at, updated_at)"
        " VALUES (?, ?, ?, '', 'pending', ?, ?, ?)",
        ("ms0", "p1", "First", 0, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones"
        " (milestone_id, project_id, title, description, status, order_index, created_at, updated_at)"
        " VALUES (?, ?, ?, '', 'pending', ?, ?, ?)",
        ("ms1", "p1", "Second", 1, NOW, NOW),
    )
    # Add a still-open WO in milestone 0.
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, status,"
        " work_order_type, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, '', 'created', 'api_endpoint', ?, ?)",
        ("wo-blocker", "p1", "ms0", "Earlier", NOW, NOW),
    )
    # Move the target WO into milestone 1.
    conn.execute(
        "UPDATE business_work_orders SET milestone_id = 'ms1' WHERE work_order_id = ?",
        (WO_ID,),
    )
    conn.commit()
    conn.close()

    result = start_work_order(
        work_order_id=WO_ID,
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
        planning_root=tmp_path / ".planning",
    )
    # CONTRACT CHANGED (WO-WO-LIFECYCLE-SURFACE, operator ruling 2026-08-26). Out-of-
    # milestone-order work is ALLOWED and REPORTED, not refused. The old gate refused
    # whenever any earlier milestone had open work, which kept a project of independent
    # milestones single-file — and refused to let the work order that removes the
    # constraint start at all ("17 work order(s) in earlier milestones are incomplete").
    #
    # Milestone order is a hint; a DECLARED DEPENDENCY is the constraint, and the test
    # below proves that half still refuses.
    assert result["ok"] is True, f"out-of-order start is allowed now: {result.get('error')}"
    assert "earlier milestones are still open" in result["out_of_milestone_order"]
    assert "add-dep" in result["out_of_milestone_order"], "and it names how to make it real"


def test_start_work_order_blocks_on_an_open_declared_dependency(
    patched_paths, db_path: Path, tmp_path: Path
) -> None:
    """The half of the gate that IS real, and must not have been lost with the other.

    Removing milestone ordering must not remove dependency enforcement — that would trade
    a false constraint for no constraint.
    """
    from core.work_orders.start import start_work_order

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO business_work_orders"
        " (work_order_id, project_id, milestone_id, title, description, status,"
        " work_order_type, created_at, updated_at)"
        " VALUES (?, ?, NULL, ?, '', 'created', 'api_endpoint', ?, ?)",
        ("wo-dep-blocker", "p1", "Must finish first", NOW, NOW),
    )
    conn.execute(
        "INSERT INTO work_order_dependencies (work_order_id, depends_on_id, created_at)"
        " VALUES (?, ?, ?)",
        (WO_ID, "wo-dep-blocker", NOW),
    )
    conn.commit()
    conn.close()

    result = start_work_order(
        work_order_id=WO_ID,
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
        planning_root=tmp_path / ".planning",
    )
    assert result["ok"] is False
    assert "declared dependenc" in result["error"]

    # And it releases once the dependency closes.
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "UPDATE business_work_orders SET status='closed' WHERE work_order_id='wo-dep-blocker'"
    )
    conn.commit()
    conn.close()
    assert (
        start_work_order(
            work_order_id=WO_ID,
            source_root=REPO_ROOT,
            dream_studio_home=tmp_path,
            planning_root=tmp_path / ".planning",
        )["ok"]
        is True
    )


def test_start_work_order_unknown_returns_error(patched_paths, tmp_path: Path) -> None:
    from core.work_orders.start import start_work_order

    result = start_work_order(
        work_order_id="nope",
        source_root=REPO_ROOT,
        dream_studio_home=tmp_path,
        planning_root=tmp_path / ".planning",
    )
    assert result["ok"] is False
    assert "not found" in result["error"]
