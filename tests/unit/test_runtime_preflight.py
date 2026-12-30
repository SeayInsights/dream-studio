"""Phase 8B local runtime preflight isolation tests."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.runtime_reliability

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from interfaces.cli import runtime_preflight  # noqa: E402


def _check(report: dict, name: str) -> dict:
    for item in report["checks"]:
        if item["name"] == name:
            return item
    raise AssertionError(f"Missing preflight check: {name}")


def _schema_db(path: Path, version: int | None) -> Path:
    conn = sqlite3.connect(path)
    try:
        if version is not None:
            conn.execute(
                "CREATE TABLE _schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO _schema_version(version, applied_at) VALUES(?, '2026-05-10')",
                (version,),
            )
            conn.commit()
    finally:
        conn.close()
    return path


def test_schema_migration_validation_does_not_import_default_connection():
    source = (REPO_ROOT / "tests" / "integration" / "test_schema_migrations.py").read_text(
        encoding="utf-8"
    )

    assert "from core.config.database import get_connection" not in source
    assert "get_connection(" not in source
    assert "tmp_path" in source


def test_preflight_module_avoids_runtime_bootstrap_apis():
    source = (REPO_ROOT / "interfaces" / "cli" / "runtime_preflight.py").read_text(encoding="utf-8")

    assert "get_connection(" not in source
    assert "paths.state_dir(" not in source
    assert "subprocess" not in source
    assert "webbrowser" not in source


def test_newer_than_code_schema_is_blocked_with_guidance(tmp_path):
    latest = runtime_preflight._latest_migration_version(REPO_ROOT)
    db = _schema_db(tmp_path / "studio.db", latest + 2)
    db.with_suffix(".db.bak").write_bytes(b"backup")

    result = runtime_preflight.inspect_schema_compatibility(db_path=db, repo_root=REPO_ROOT)

    assert result["status"] == "blocked_newer_than_code"
    assert result["severity"] == "error"
    assert result["compatible"] is False
    assert result["schema_version"] == latest + 2
    assert result["backup_exists"] is True
    assert runtime_preflight.schema_compatibility_is_blocking(result) is True
    assert "Do not manually edit _schema_version" in "\n".join(result["guidance"])


def test_compatible_schema_reports_compatible(tmp_path):
    latest = runtime_preflight._latest_migration_version(REPO_ROOT)
    db = _schema_db(tmp_path / "studio.db", latest)

    result = runtime_preflight.inspect_schema_compatibility(db_path=db, repo_root=REPO_ROOT)

    assert result["status"] == "compatible"
    assert result["severity"] == "info"
    assert result["compatible"] is True
    assert result["schema_current"] is True


def test_older_schema_reports_migration_available_without_mutating(tmp_path):
    latest = runtime_preflight._latest_migration_version(REPO_ROOT)
    db = _schema_db(tmp_path / "studio.db", latest - 1)

    result = runtime_preflight.inspect_schema_compatibility(db_path=db, repo_root=REPO_ROOT)
    conn = sqlite3.connect(db)
    try:
        stored = conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]
    finally:
        conn.close()

    assert result["status"] == "migration_available"
    assert result["severity"] == "warning"
    assert result["compatible"] is True
    assert stored == latest - 1


def test_missing_schema_version_reports_unknown_without_mutating(tmp_path):
    db = _schema_db(tmp_path / "studio.db", None)

    result = runtime_preflight.inspect_schema_compatibility(db_path=db, repo_root=REPO_ROOT)

    assert result["status"] == "unknown_missing_schema_version"
    assert result["severity"] == "warning"
    assert result["compatible"] is None
    assert result["schema_version"] is None


def test_preflight_reports_missing_db_without_creating_runtime_dirs(tmp_path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    report = runtime_preflight.run_preflight(
        runtime_preflight.PreflightConfig(
            repo_root=REPO_ROOT,
            home=fake_home,
            replay_migrations=False,
        )
    )

    runtime_db = _check(report, "runtime_db")
    assert runtime_db["status"] == "missing"
    assert runtime_db["details"]["created"] is False
    assert report["read_only"] is True
    assert not (fake_home / ".dream-studio").exists()


def test_fresh_migration_replay_uses_temp_db_not_runtime_db(tmp_path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    report = runtime_preflight.run_preflight(
        runtime_preflight.PreflightConfig(repo_root=REPO_ROOT, home=fake_home)
    )

    replay = _check(report, "fresh_migration_replay")
    assert replay["status"] == "ok"
    assert replay["details"]["used_canonical_db"] is False
    assert str(fake_home) not in replay["details"]["temp_db_path"]
    assert replay["details"]["canonical_db_path"].endswith(".dream-studio\\state\\studio.db") or (
        replay["details"]["canonical_db_path"].endswith(".dream-studio/state/studio.db")
    )
    assert not (fake_home / ".dream-studio").exists()


def test_preflight_checks_no_hook_manifest_the_repository_does_not_carry(tmp_path):
    """``hooks/hooks.json`` was deleted from the repository (#1002) and nothing writes it, so a
    check of it reported ``missing hooks.json`` as an error on every run, and the preflight exited
    1 whatever the runtime was. A hook manifest is not an input to the preflight."""
    assert not (REPO_ROOT / "hooks" / "hooks.json").exists()
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    report = runtime_preflight.run_preflight(
        runtime_preflight.PreflightConfig(
            repo_root=REPO_ROOT,
            home=fake_home,
            replay_migrations=False,
        )
    )

    assert "hooks" not in [item["name"] for item in report["checks"]]
    assert "missing hooks.json" not in str(report)
