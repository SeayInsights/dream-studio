"""Registering a project does not write a marker file unless asked."""

from __future__ import annotations


def test_register_project_no_marker_default(tmp_path, monkeypatch):
    """register_project with write_marker=False does not create marker file."""
    import sqlite3

    db_path = tmp_path / "state" / "studio.db"
    db_path.parent.mkdir()
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db_path))

    # Minimal DB setup
    conn = sqlite3.connect(str(db_path))
    conn.execute("""CREATE TABLE business_projects (
            project_id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT,
            status TEXT NOT NULL DEFAULT 'active', project_path TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            source_event_id TEXT, last_event_id TEXT,
            total_sessions INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            last_session_at TEXT,
            detected_stack TEXT, stack_json TEXT
        )""")
    conn.commit()
    conn.close()

    repo_dir = tmp_path / "target_repo"
    repo_dir.mkdir()

    from core.projects.mutations import register_project

    result = register_project(
        name="TestRepo",
        project_path=repo_dir,
        write_marker=False,
        source_root=tmp_path,
        dream_studio_home=tmp_path,
    )

    assert result["ok"] is True
    assert result["marker_written"] is False
    assert not (repo_dir / ".dream-studio-project").exists(), "No marker should be written"
