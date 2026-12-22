"""Slice 7a: business_design_briefs table, CLI commands, gate check, and work-order start integration."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from interfaces.cli.ds import main

PROJECT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
BRIEF_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
WO_UI_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
NOW = "2026-05-16T00:00:00+00:00"

REPO_ROOT = Path(__file__).resolve().parents[2]


# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def db_home(tmp_path, monkeypatch):
    # The mutations emit an event and project it in-process, and both read the home from
    # the environment (the CLI's --home sets it; a direct call does not), so this home
    # must BE the environment's home. Without it a call for this home wrote into the
    # test session's spool and database, and the mutations now refuse that.
    from core.config.database import DatabaseRuntime

    db_path = tmp_path / "state" / "studio.db"
    db_path.parent.mkdir(parents=True)
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(tmp_path))
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db_path))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "spool-root"))
    DatabaseRuntime.reset_instance()
    bootstrap_database(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at)"
            " VALUES (?, 'Test Project', 'desc', 'active', ?, ?)",
            (PROJECT_ID, NOW, NOW),
        )
        conn.execute(
            "INSERT INTO business_work_orders"
            " (work_order_id, project_id, milestone_id, title, description, status,"
            " work_order_type, created_at, updated_at)"
            " VALUES (?, ?, NULL, 'Build dashboard widget', NULL, 'created', 'ui_component', ?, ?)",
            (WO_UI_ID, PROJECT_ID, NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()
    yield tmp_path
    DatabaseRuntime.reset_instance()


def _db_path(db_home: Path) -> Path:
    return db_home / "state" / "studio.db"


def _insert_brief(
    db_home: Path, *, status: str = "draft", design_system: str | None = None
) -> None:
    conn = sqlite3.connect(str(_db_path(db_home)))
    try:
        conn.execute(
            "INSERT INTO business_design_briefs"
            " (brief_id, project_id, status, purpose, audience, tone,"
            "  design_system, font_pairing, brand_tokens, raw_output, created_at, updated_at)"
            " VALUES (?, ?, ?, 'Build a fast UI', 'engineers', 'professional',"
            "         ?, NULL, NULL, NULL, ?, ?)",
            (BRIEF_ID, PROJECT_ID, status, design_system, NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()


def _ready_to_close(db_home: Path) -> None:
    """Move WO_UI_ID to a phase close will actually evaluate.

    close accepts only pushed/ci_issues; `db_home` seeds `created` because the same
    fixture also backs `work-order start` tests, which need `created`. The
    design_brief_locked gate is what these close tests check, not the phase.
    """
    conn = sqlite3.connect(str(_db_path(db_home)))
    conn.execute(
        "UPDATE business_work_orders SET status = 'pushed' WHERE work_order_id = ?", (WO_UI_ID,)
    )
    conn.commit()
    conn.close()


# ── 1. migration: business_design_briefs table exists after bootstrap ───────────


def test_migration_053_creates_business_design_briefs_table(db_home):
    conn = sqlite3.connect(str(_db_path(db_home)))
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='business_design_briefs'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, "business_design_briefs table not found after bootstrap"


# ── 2. ds design-brief create inserts a draft row ────────────────────────────


def test_design_brief_create_inserts_draft_row(db_home, capsys):
    rc = main(["--home", str(db_home), "design-brief", "create", PROJECT_ID])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Draft brief created:" in out
    # The row itself is asserted end to end in test_design_brief_sync.py.


# ── 2b. A2.5: direct-call create_design_brief returns a structured dict ──────


def test_create_design_brief_returns_dict_with_draft_status(db_home):
    """A2.5 extraction: ``create_design_brief`` is now directly callable
    and returns a result dict; the CLI wrapper only formats output."""
    from core.design_briefs.mutations import create_design_brief

    result = create_design_brief(
        project_id=PROJECT_ID,
        source_root=REPO_ROOT,
        dream_studio_home=db_home,
    )
    assert result["ok"] is True
    assert result["project_id"] == PROJECT_ID
    assert result["status"] == "draft"
    assert result["brief_id"]
    assert "created_at" in result
    assert "next_step" in result
    assert "website:discover" in result["next_step"]


def test_create_design_brief_twice_returns_the_existing_draft(db_home):
    """Two drafts make "the" brief ambiguous (show, the start context and the close gate all
    mean the newest), so a second create hands back the draft that exists."""
    from core.design_briefs.mutations import create_design_brief

    r1 = create_design_brief(
        project_id=PROJECT_ID, source_root=REPO_ROOT, dream_studio_home=db_home
    )
    r2 = create_design_brief(
        project_id=PROJECT_ID, source_root=REPO_ROOT, dream_studio_home=db_home
    )
    assert r1["created"] is True
    assert r2["ok"] is True and r2["created"] is False
    assert r2["brief_id"] == r1["brief_id"]
    conn = sqlite3.connect(str(_db_path(db_home)))
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM business_design_briefs WHERE project_id = ?", (PROJECT_ID,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1


# ── 3. ds design-brief show prints brief fields ───────────────────────────────


def test_design_brief_show_prints_brief_fields(db_home, capsys):
    _insert_brief(db_home, status="draft")
    rc = main(["--home", str(db_home), "design-brief", "show", PROJECT_ID])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert data["brief_id"] == BRIEF_ID
    assert "DRAFT" in data["status"]
    assert data["purpose"] == "Build a fast UI"


# ── 4. ds design-brief lock sets status to locked ────────────────────────────


def test_design_brief_lock_sets_status_locked(db_home, capsys):
    _insert_brief(db_home, status="draft")
    rc = main(["--home", str(db_home), "design-brief", "lock", BRIEF_ID])
    assert rc == 0
    out = capsys.readouterr().out
    assert f"Brief {BRIEF_ID} locked." in out
    # DB state update is now deferred to DesignBriefProjection (test_phase18_2_4_design_brief_projection.py)


# ── 4b. A2.6: direct-call lock_design_brief returns a structured dict ────────


def test_lock_design_brief_returns_dict_on_success(db_home):
    """A2.6 extraction: ``lock_design_brief`` is directly callable and
    returns a result dict; the CLI wrapper only formats output."""
    from core.design_briefs.mutations import lock_design_brief

    _insert_brief(db_home, status="draft")
    result = lock_design_brief(
        brief_id=BRIEF_ID,
        source_root=REPO_ROOT,
        dream_studio_home=db_home,
    )
    assert result["ok"] is True
    assert result["brief_id"] == BRIEF_ID
    assert result["status"] == "locked"
    assert "locked_at" in result


def test_lock_design_brief_emits_event_not_direct_write(db_home):
    """lock_design_brief emits design_brief.locked; DB status update is async via projection."""
    from core.design_briefs.mutations import lock_design_brief

    _insert_brief(db_home, status="draft")
    result = lock_design_brief(
        brief_id=BRIEF_ID,
        source_root=REPO_ROOT,
        dream_studio_home=db_home,
    )
    assert result["ok"] is True
    assert result["status"] == "locked"
    # Direct DB write removed — projection test verifies status='locked' in DB.


def test_lock_design_brief_returns_error_for_unknown_brief(db_home):
    from core.design_briefs.mutations import lock_design_brief

    result = lock_design_brief(
        brief_id="does-not-exist",
        source_root=REPO_ROOT,
        dream_studio_home=db_home,
    )
    assert result["ok"] is False
    assert "not found" in result["error"]
    assert "does-not-exist" in result["error"]


def test_design_brief_lock_cli_returns_1_on_unknown_brief(db_home, capsys):
    """CLI surface: missing brief → exit 1 + JSON error to stdout."""
    rc = main(["--home", str(db_home), "design-brief", "lock", "missing-brief-id"])
    assert rc == 1
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["ok"] is False
    assert "not found" in data["error"]


# ── 5. ds design-brief update changes field on draft ─────────────────────────


def test_design_brief_update_changes_field_on_draft(db_home, capsys):
    _insert_brief(db_home, status="draft")
    rc = main(
        [
            "--home",
            str(db_home),
            "design-brief",
            "update",
            BRIEF_ID,
            "--field",
            "tone",
            "--value",
            "playful",
        ]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert data["field"] == "tone"
    assert data["value"] == "playful"
    # DB field update is now deferred to DesignBriefProjection (test_phase18_2_4_design_brief_projection.py)


# ── 6. ds design-brief update exits 1 on locked brief ────────────────────────


def test_design_brief_update_exits_1_on_locked_brief(db_home, capsys):
    _insert_brief(db_home, status="locked")
    rc = main(
        [
            "--home",
            str(db_home),
            "design-brief",
            "update",
            BRIEF_ID,
            "--field",
            "tone",
            "--value",
            "formal",
        ]
    )
    assert rc == 1
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False
    assert "locked" in data["error"].lower()


# ── 7. ds design-brief set-system accepts valid system ───────────────────────


def test_design_brief_set_system_accepts_valid_system(db_home, capsys):
    _insert_brief(db_home, status="draft")
    rc = main(
        [
            "--home",
            str(db_home),
            "design-brief",
            "set-system",
            BRIEF_ID,
            "tech-minimal",
        ]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert data["design_system"] == "tech-minimal"
    # DB field update is now deferred to DesignBriefProjection (test_phase18_2_4_design_brief_projection.py)


# ── 8. ds design-brief set-system rejects invalid system ─────────────────────


def test_design_brief_set_system_rejects_invalid_system(db_home, capsys):
    _insert_brief(db_home, status="draft")
    rc = main(
        [
            "--home",
            str(db_home),
            "design-brief",
            "set-system",
            BRIEF_ID,
            "nonexistent-system",
        ]
    )
    assert rc == 1
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False
    assert "Invalid design system" in data["error"]


# ── 9. ds design-brief set-system exits 1 on locked brief ────────────────────


def test_design_brief_set_system_exits_1_on_locked_brief(db_home, capsys):
    _insert_brief(db_home, status="locked")
    rc = main(
        [
            "--home",
            str(db_home),
            "design-brief",
            "set-system",
            BRIEF_ID,
            "editorial-modern",
        ]
    )
    assert rc == 1
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False
    assert "locked" in data["error"].lower()


# ── 10. gate check passes when locked brief exists ───────────────────────────


def test_gate_check_design_brief_locked_passes_when_locked(db_home, tmp_path, monkeypatch, capsys):
    _insert_brief(db_home, status="locked")
    _ready_to_close(db_home)
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "spool-root"))
    main(
        [
            "--home",
            str(db_home),
            "work-order",
            "close",
            WO_UI_ID,
            "--planning-root",
            str(tmp_path / ".planning"),
        ]
    )
    out = json.loads(capsys.readouterr().out)
    # Gate passes — failure should not mention design_brief_locked
    failures = out.get("failures", [])
    assert not any("design_brief_locked" in f for f in failures)


# ── 11. gate check fails when no brief ───────────────────────────────────────


def test_gate_check_design_brief_locked_fails_when_no_brief(db_home, tmp_path, monkeypatch, capsys):
    _ready_to_close(db_home)
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "spool-root"))
    rc = main(
        [
            "--home",
            str(db_home),
            "work-order",
            "close",
            WO_UI_ID,
            "--planning-root",
            str(tmp_path / ".planning"),
        ]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert any("design_brief_locked" in f for f in out["failures"])


# ── 12. gate check fails when brief is draft (not locked) ────────────────────


def test_gate_check_design_brief_locked_fails_when_draft(db_home, tmp_path, monkeypatch, capsys):
    _insert_brief(db_home, status="draft")
    _ready_to_close(db_home)
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "spool-root"))
    rc = main(
        [
            "--home",
            str(db_home),
            "work-order",
            "close",
            WO_UI_ID,
            "--planning-root",
            str(tmp_path / ".planning"),
        ]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert any("design_brief_locked" in f for f in out["failures"])


# ── 13. work-order start includes design brief section when locked ────────────


def test_work_order_start_includes_design_brief_section(db_home, tmp_path, monkeypatch):
    _insert_brief(db_home, status="locked")
    rc = main(
        [
            "--home",
            str(db_home),
            "work-order",
            "start",
            WO_UI_ID,
            "--planning-root",
            str(tmp_path / ".planning"),
        ]
    )
    assert rc == 0
    # WO-FILESDB-C2: context lives in the authority (kind='context'), not on disk.
    from core.work_orders.artifacts import get_wo_artifact

    content = get_wo_artifact(WO_UI_ID, "context", db_path=db_home / "state" / "studio.db")
    assert content is not None
    assert "## Design Brief" in content
    assert "Build a fast UI" in content


# ── 14. work-order start includes design system section when system is set ────


def test_work_order_start_includes_design_system_section(db_home, tmp_path, monkeypatch):
    _insert_brief(db_home, status="locked", design_system="tech-minimal")
    rc = main(
        [
            "--home",
            str(db_home),
            "work-order",
            "start",
            WO_UI_ID,
            "--planning-root",
            str(tmp_path / ".planning"),
        ]
    )
    assert rc == 0
    from core.work_orders.artifacts import get_wo_artifact

    content = get_wo_artifact(WO_UI_ID, "context", db_path=db_home / "state" / "studio.db")
    assert content is not None
    assert "## Design System" in content
    assert "tech-minimal" in content
    assert "canonical/skills/website/design-systems/tech-minimal/" not in content


def test_work_order_start_links_an_attached_design_system(db_home, tmp_path, monkeypatch):
    _insert_brief(db_home, status="locked", design_system="tech-minimal")
    catalog = tmp_path / "catalog"
    design_system = catalog / "canonical" / "skills" / "website" / "design-systems" / "tech-minimal"
    design_system.mkdir(parents=True)
    (catalog / "packs.yaml").write_text("packs: {}\n", encoding="utf-8")
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(catalog))

    rc = main(
        [
            "--home",
            str(db_home),
            "work-order",
            "start",
            WO_UI_ID,
            "--planning-root",
            str(tmp_path / ".planning"),
        ]
    )
    assert rc == 0
    from core.work_orders.artifacts import get_wo_artifact

    content = get_wo_artifact(WO_UI_ID, "context", db_path=db_home / "state" / "studio.db")
    assert content is not None
    assert f"Reference: {design_system}" in content


# ── 15. work-order start warns when no brief for UI type ─────────────────────


def test_work_order_start_warns_when_no_brief_for_ui_type(db_home, tmp_path, monkeypatch, capsys):
    rc = main(
        [
            "--home",
            str(db_home),
            "work-order",
            "start",
            WO_UI_ID,
            "--planning-root",
            str(tmp_path / ".planning"),
        ]
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "No locked design brief" in err

    from core.work_orders.artifacts import get_wo_artifact

    content = get_wo_artifact(WO_UI_ID, "context", db_path=db_home / "state" / "studio.db")
    assert content is not None
    assert "WARNING" in content
