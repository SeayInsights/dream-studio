"""Tests for WS 8c-1: Global ds Entry Point."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

# ── ds_entry.py existence and structure ───────────────────────────────────────

REPO_ROOT = Path(__file__).resolve().parents[2]
DS_ENTRY = REPO_ROOT / "interfaces" / "cli" / "ds_entry.py"


def test_studio_cli_has_no_skill_command():
    from interfaces.cli.ds import build_parser

    parser = build_parser()
    commands = next(action for action in parser._actions if action.dest == "command")
    assert "skill" not in commands.choices


def test_ds_entry_exists():
    assert DS_ENTRY.is_file(), f"ds_entry.py not found at {DS_ENTRY}"


def test_ds_entry_resolves_repo_root_from_file():
    content = DS_ENTRY.read_text(encoding="utf-8")
    assert "Path(__file__).resolve()" in content
    assert "repo_root" in content or "parent.parent" in content


def test_ds_entry_adds_repo_root_to_sys_path():
    content = DS_ENTRY.read_text(encoding="utf-8")
    assert "sys.path" in content


# ── Launcher writing ───────────────────────────────────────────────────────────


# ── Doctor expanded checks (Slice 9c) ─────────────────────────────────────────

REPO_ROOT_9C = Path(__file__).resolve().parents[2]


def _get_doctor_status():
    import sys

    if str(REPO_ROOT_9C) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT_9C))
    from interfaces.cli.commands.system import _doctor_status

    return _doctor_status


def _minimal_sqlite(tmp_path: Path) -> Path:
    """Create a minimal studio.db with _schema_version table."""
    from core.config.sqlite_bootstrap import bootstrap_database

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "studio.db"
    bootstrap_database(db_path)
    return db_path


def test_doctor_reports_studio_hook_absence(tmp_path):
    """Doctor reports whether the old Studio hook registrations remain."""
    _minimal_sqlite(tmp_path)
    ds_home = tmp_path

    _doctor_status = _get_doctor_status()

    with patch("interfaces.cli.ds.Path"):
        # We only need the new check keys to exist — mock resolve_installed_runtime_paths
        pass

    # Direct call with real tmp_path
    with patch("interfaces.cli.ds.resolve_installed_runtime_paths") as mock_rip:
        mock_rt = MagicMock()
        mock_rt.source_root = REPO_ROOT_9C
        mock_rt.dream_studio_home = ds_home
        mock_rt.sqlite_path = tmp_path / "state" / "studio.db"
        mock_rip.return_value = mock_rt
        with patch("interfaces.cli.ds.Path.home", return_value=tmp_path / "claude"):
            result = _doctor_status(source_root=REPO_ROOT_9C, dream_studio_home=ds_home)

    assert "studio_hooks_absent" in result["checks"]
    assert isinstance(result["checks"]["studio_hooks_absent"], bool)


def test_doctor_fix_does_not_repair_optional_catalog_content(tmp_path):
    from core.health.doctor_main import run_doctor_checks

    _minimal_sqlite(tmp_path)
    with (
        patch("core.health.doctor_main.claude_config_root", return_value=tmp_path / "claude"),
        patch("core.health.doctor_main._check_dispatcher_hooks", return_value=False),
        patch(
            "core.health.doctor_main._check_version_current",
            return_value={"repo": "same", "installed": "same", "current": True},
        ),
        patch(
            "core.health.doctor_main._check_skills_installed",
            create=True,
            side_effect=AssertionError("Studio inspected optional skills"),
        ),
        patch(
            "core.health.doctor_main._check_agents_installed",
            create=True,
            side_effect=AssertionError("Studio inspected optional agents"),
        ),
        patch("core.health.doctor_main.subprocess.run") as run,
    ):
        result = run_doctor_checks(source_root=REPO_ROOT_9C, dream_studio_home=tmp_path, fix=True)

    assert "skills_installed" not in result["checks"]
    assert "agents_installed" not in result["checks"]
    assert not any("integrate" in str(call) for call in run.call_args_list)


def test_doctor_checks_failed_events(tmp_path):
    """Doctor output includes failed_events key with count."""
    _minimal_sqlite(tmp_path)
    _doctor_status = _get_doctor_status()

    with patch("interfaces.cli.ds.resolve_installed_runtime_paths") as mock_rip:
        mock_rt = MagicMock()
        mock_rt.source_root = REPO_ROOT_9C
        mock_rt.dream_studio_home = tmp_path
        mock_rt.sqlite_path = tmp_path / "state" / "studio.db"
        mock_rip.return_value = mock_rt
        with patch("interfaces.cli.ds.Path.home", return_value=tmp_path / "claude"):
            result = _doctor_status(source_root=REPO_ROOT_9C, dream_studio_home=tmp_path)

    fe = result["checks"]["failed_events"]
    assert "count" in fe
    assert isinstance(fe["count"], int)


def test_doctor_checks_version_current(tmp_path):
    """Doctor output includes version_current key with repo/installed/current fields."""
    _minimal_sqlite(tmp_path)
    _doctor_status = _get_doctor_status()

    with patch("interfaces.cli.ds.resolve_installed_runtime_paths") as mock_rip:
        mock_rt = MagicMock()
        mock_rt.source_root = REPO_ROOT_9C
        mock_rt.dream_studio_home = tmp_path
        mock_rt.sqlite_path = tmp_path / "state" / "studio.db"
        mock_rip.return_value = mock_rt
        with patch("interfaces.cli.ds.Path.home", return_value=tmp_path / "claude"):
            result = _doctor_status(source_root=REPO_ROOT_9C, dream_studio_home=tmp_path)

    vc = result["checks"]["version_current"]
    assert "repo" in vc
    assert "installed" in vc
    assert "current" in vc
    assert isinstance(vc["current"], bool)


def test_doctor_status_is_fail_when_failed_events_nonzero(tmp_path):
    """Doctor status must be 'fail' when failed_events count > 0."""
    _minimal_sqlite(tmp_path)
    _doctor_status = _get_doctor_status()

    # Create a failed event file
    failed_dir = tmp_path / "events" / "failed"
    failed_dir.mkdir(parents=True, exist_ok=True)
    (failed_dir / "event1.json").write_text("{}", encoding="utf-8")

    with patch("interfaces.cli.ds.resolve_installed_runtime_paths") as mock_rip:
        mock_rt = MagicMock()
        mock_rt.source_root = REPO_ROOT_9C
        mock_rt.dream_studio_home = tmp_path
        mock_rt.sqlite_path = tmp_path / "state" / "studio.db"
        mock_rip.return_value = mock_rt
        with patch("interfaces.cli.ds.Path.home", return_value=tmp_path / "claude"):
            with patch("interfaces.cli.commands.system._check_dispatcher_hooks", return_value=True):
                with patch(
                    "interfaces.cli.commands.system._check_version_current",
                    return_value={"repo": "2026-05-17", "installed": "2026-05-17", "current": True},
                ):
                    result = _doctor_status(source_root=REPO_ROOT_9C, dream_studio_home=tmp_path)

    assert result["status"] == "fail"
    assert result["checks"]["failed_events"]["count"] == 1
