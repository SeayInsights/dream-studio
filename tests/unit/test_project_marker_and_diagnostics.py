"""Project-marker resolution from a cwd, the diagnostics log, and `ds project register --path`."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, UTC
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database

# ── shared fixture data ────────────────────────────────────────────────────────

PROJECT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
MILESTONE_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
WO_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
TASK_A = "11111111-1111-1111-1111-111111111111"
# Anchor relative to now so fixture data stays valid regardless of wall-clock date.
# A hardcoded absolute date is a dormant time-bomb: if windowed queries are added
# later, they would silently exclude stale fixture rows.
NOW = (datetime.now(UTC) - timedelta(days=7)).isoformat()
ORPHAN_PROJECT_ID = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"


@pytest.fixture
def db_home(tmp_path):
    db_path = tmp_path / "state" / "studio.db"
    db_path.parent.mkdir(parents=True)
    bootstrap_database(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at)"
            " VALUES (?, 'Test Project', 'desc', 'active', ?, ?)",
            (PROJECT_ID, NOW, NOW),
        )
        conn.execute(
            "INSERT INTO business_milestones"
            " (milestone_id, project_id, title, status, created_at, updated_at)"
            " VALUES (?, ?, 'M1', 'active', ?, ?)",
            (MILESTONE_ID, PROJECT_ID, NOW, NOW),
        )
        conn.execute(
            "INSERT INTO business_work_orders"
            " (work_order_id, project_id, milestone_id, title, description, status,"
            " work_order_type, created_at, updated_at)"
            " VALUES (?, ?, ?, 'WO1', NULL, 'in_progress', 'documentation', ?, ?)",
            (WO_ID, PROJECT_ID, MILESTONE_ID, NOW, NOW),
        )
        conn.execute(
            "INSERT INTO business_tasks"
            " (task_id, work_order_id, project_id, title, description, status,"
            " created_at, updated_at)"
            " VALUES (?, ?, ?, 'Task A', 'desc A', 'pending', ?, ?)",
            (TASK_A, WO_ID, PROJECT_ID, NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()
    return tmp_path


def _diag_entries(diag_dir: Path, source_prefix: str = "") -> list[dict]:
    entries = []
    for f in diag_dir.glob("*.jsonl"):
        if source_prefix and source_prefix not in f.stem:
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entries.append(json.loads(line))
    return entries


# ── diagnostics unit tests ─────────────────────────────────────────────────────


def test_log_diagnostic_writes_entry_with_expected_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("DS_DIAGNOSTICS_DIR", str(tmp_path))

    from core.telemetry.diagnostics import log_diagnostic

    log_diagnostic(
        category="anomaly",
        source="token_capture.handle_post_tool_use",
        context={"tool_name": "Read"},
        details={"error_message": "test"},
        session_id="sess_01",
    )

    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 1
    entry = json.loads(files[0].read_text(encoding="utf-8").strip())
    assert entry["category"] == "anomaly"
    assert entry["source"] == "token_capture.handle_post_tool_use"
    assert entry["context"]["tool_name"] == "Read"
    assert "ts" in entry


def test_log_diagnostic_uses_source_prefix_filename(tmp_path, monkeypatch):
    monkeypatch.setenv("DS_DIAGNOSTICS_DIR", str(tmp_path))

    from core.telemetry.diagnostics import log_diagnostic

    log_diagnostic(category="failure", source="cwd_resolver._parse_marker")

    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 1
    assert files[0].name == "cwd-resolver.jsonl"


def test_log_diagnostic_never_raises_when_dir_unwritable(tmp_path, monkeypatch):
    # Point to a file path (not a dir) so mkdir fails.
    fake = tmp_path / "not_a_dir.txt"
    fake.write_text("x", encoding="utf-8")
    monkeypatch.setenv("DS_DIAGNOSTICS_DIR", str(fake / "subdir"))

    from core.telemetry.diagnostics import log_diagnostic

    # Must not raise.
    log_diagnostic(category="anomaly", source="test.source", details={"msg": "ok"})


def test_log_diagnostic_env_override_honored(tmp_path, monkeypatch):
    custom_dir = tmp_path / "custom_diag"
    custom_dir.mkdir()
    monkeypatch.setenv("DS_DIAGNOSTICS_DIR", str(custom_dir))

    from core.telemetry.diagnostics import log_diagnostic

    log_diagnostic(category="performance", source="token_capture.spool", duration_ms=123.4)

    files = list(custom_dir.glob("*.jsonl"))
    assert len(files) == 1


# ── ds project register --path unit tests ─────────────────────────────────────


def test_project_register_cli_writes_marker_to_path(db_home, tmp_path, monkeypatch):
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(db_home))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "spool-root"))
    monkeypatch.setenv("DS_DIAGNOSTICS_DIR", str(tmp_path / "diag"))

    project_dir = tmp_path / "my_project"
    project_dir.mkdir()

    import io
    from contextlib import redirect_stdout

    from interfaces.cli.ds import main

    buf = io.StringIO()
    with redirect_stdout(buf):
        exit_code = main(
            ["project", "register", "--name", "My Project", "--path", str(project_dir)]
        )

    assert exit_code == 0
    marker_path = project_dir / ".dream-studio-project"
    assert marker_path.exists()
    data = json.loads(marker_path.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    assert "project_id" in data
    assert data["project_name"] == "My Project"
    assert "created_at" in data


def test_project_register_cli_requires_path(db_home, monkeypatch):
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db_home / "state" / "studio.db"))

    # Argparse should refuse to parse without --path.
    with pytest.raises(SystemExit) as exc_info:
        from interfaces.cli.ds import main

        main(["project", "register", "--name", "No Path Project"])
    assert exc_info.value.code != 0


def test_project_register_api_without_path_logs_warning(db_home, tmp_path, monkeypatch):
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db_home / "state" / "studio.db"))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "spool-root"))
    diag_dir = tmp_path / "diag"
    diag_dir.mkdir()
    monkeypatch.setenv("DS_DIAGNOSTICS_DIR", str(diag_dir))

    from core.projects.mutations import register_project

    result = register_project(
        name="Programmatic Project",
        project_path=None,
        source_root=db_home,
        dream_studio_home=db_home,
    )

    assert result["ok"] is True
    assert result["marker_written"] is False
    entries = _diag_entries(diag_dir)
    assert any("marker not created" in str(e.get("details", {})) for e in entries)


def test_project_register_api_with_path_writes_marker(db_home, tmp_path, monkeypatch):
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db_home / "state" / "studio.db"))
    monkeypatch.setenv("DS_SPOOL_ROOT", str(tmp_path / "spool-root"))

    project_dir = tmp_path / "proj"
    project_dir.mkdir()

    from core.projects.mutations import register_project

    result = register_project(
        name="API Project",
        project_path=project_dir,
        source_root=db_home,
        dream_studio_home=db_home,
    )

    assert result["ok"] is True
    assert result["marker_written"] is True
    marker_path = project_dir / ".dream-studio-project"
    assert marker_path.exists()
    data = json.loads(marker_path.read_text(encoding="utf-8"))
    assert data["project_id"] == result["project_id"]
