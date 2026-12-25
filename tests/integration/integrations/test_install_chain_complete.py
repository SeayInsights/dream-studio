"""Integration tests for Workstream 9d — complete install chain.

Tests run against the real canonical/ tree in the repo.
Never writes to real ~/.claude or ~/.dream-studio — uses tmp_path.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def config_root(tmp_path):
    cr = tmp_path / "claude_config"
    cr.mkdir()
    return cr


def _make_installer(config_root, ds_home):
    import sys

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from integrations.installer.claude_code import ClaudeCodeInstaller

    return ClaudeCodeInstaller(
        config_root,
        "user",
        canonical_root=REPO_ROOT / "canonical",
        ds_home=ds_home,
    )


# ── Optional catalog content ─────────────────────────────────────────────────


def test_install_does_not_bundle_catalog_skills(config_root, ds_home):
    installer = _make_installer(config_root, ds_home)
    installer.install("execute")
    assert not (config_root / "skills").exists()


def test_install_writes_studio_projection_without_catalog(config_root, ds_home):
    installer = _make_installer(config_root, ds_home)
    installer.install("execute")
    assert (config_root / "CLAUDE.md").is_file()
    assert (config_root / "AGENTS.md").is_file()


# ── Agents selected separately from the catalog ─────────────────────────────


def test_install_does_not_bundle_catalog_agents(config_root, ds_home):
    installer = _make_installer(config_root, ds_home)
    installer.install("execute")
    assert not (config_root / "agents").exists()


def test_install_does_not_write_readme_agent(config_root, ds_home):
    installer = _make_installer(config_root, ds_home)
    installer.install("execute")
    assert not (config_root / "agents" / "README.md").is_file()


def test_installed_agent_count_matches_source(config_root, ds_home):
    installer = _make_installer(config_root, ds_home)
    result = installer.install("execute")

    assert result["agents_installed"] == []


# ── Dispatcher hooks in settings.json ────────────────────────────────────────


# ── installed-version written ─────────────────────────────────────────────────


def test_install_writes_installed_version_matching_repo_version(config_root, ds_home):
    """installed-version file matches VERSION file after install."""
    installer = _make_installer(config_root, ds_home)
    installer.install("execute")

    version_src = REPO_ROOT / "VERSION"
    if not version_src.is_file():
        pytest.skip("No VERSION file at repo root")

    version_installed = ds_home / "state" / "installed-version"
    assert version_installed.is_file(), "installed-version file not written"
    assert (
        version_installed.read_text(encoding="utf-8").strip()
        == version_src.read_text(encoding="utf-8").strip()
    )


# ── Post-install validation ───────────────────────────────────────────────────


def test_install_result_validation_passes(config_root, ds_home):
    """Post-install validation in install result reports pass=True."""
    installer = _make_installer(config_root, ds_home)
    result = installer.install("execute")
    v = result["validation"]
    assert v["studio_hooks_absent"] is True
    assert v["pass"] is True


# ── Doctor check after install ────────────────────────────────────────────────


def test_doctor_checks_pass_after_install(config_root, ds_home, tmp_path):
    """After a Studio-only install, doctor reports no required catalog content."""
    import sys

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from interfaces.cli.commands.system import (
        _check_dispatcher_hooks,
        _check_skills_installed,
        _check_agents_installed,
    )

    installer = _make_installer(config_root, ds_home)
    installer.install("execute")

    assert _check_dispatcher_hooks(config_root) is False

    skills_info = _check_skills_installed(config_root, source_root=REPO_ROOT)
    assert skills_info["installed"] == 0
    assert skills_info["missing"] == []

    agents_info = _check_agents_installed(config_root, source_root=REPO_ROOT)
    assert agents_info["installed"] == 0
    assert agents_info["missing"] == []
