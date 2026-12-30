"""Tests for WS 9e-3 — install scripts and Python preflight."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_INSTALL_SH = _REPO_ROOT / "install.sh"
_INSTALL_PS1 = _REPO_ROOT / "install.ps1"


# ── install.sh ────────────────────────────────────────────────────────────────


def test_install_sh_exists():
    assert _INSTALL_SH.is_file(), "install.sh must exist at repo root"


def test_install_sh_contains_python_version_check():
    content = _INSTALL_SH.read_text(encoding="utf-8")
    assert "3" in content and "12" in content, "install.sh must check for Python 3.12+"


def test_install_sh_contains_auto_install_logic():
    content = _INSTALL_SH.read_text(encoding="utf-8")
    # Must try to install Python automatically via brew/apt-get/dnf
    assert (
        "brew" in content or "apt-get" in content or "dnf" in content
    ), "install.sh must contain auto-install logic (brew/apt-get/dnf)"


def test_install_sh_self_installs_the_app():
    """`ds self-install` takes no --config-root: the script must pass only flags it has."""
    content = _INSTALL_SH.read_text(encoding="utf-8")
    assert "self-install --execute" in content
    assert "--config-root" not in content


def test_install_sh_calls_doctor():
    content = _INSTALL_SH.read_text(encoding="utf-8")
    assert "doctor" in content, "install.sh must call 'ds doctor' for health check"


# ── install.ps1 ───────────────────────────────────────────────────────────────


def test_install_ps1_exists():
    assert _INSTALL_PS1.is_file(), "install.ps1 must exist at repo root"


def test_install_ps1_contains_python_version_check():
    content = _INSTALL_PS1.read_text(encoding="utf-8")
    assert "3" in content and "12" in content, "install.ps1 must check for Python 3.12+"


def test_install_ps1_contains_auto_install_logic():
    content = _INSTALL_PS1.read_text(encoding="utf-8")
    # Must try to install Python via winget
    assert "winget" in content, "install.ps1 must contain auto-install logic (winget)"


def test_install_ps1_self_installs_the_app():
    """`ds self-install` takes no --config-root: the script must pass only flags it has."""
    content = _INSTALL_PS1.read_text(encoding="utf-8")
    assert "self-install --execute" in content
    assert "--config-root" not in content


def test_install_ps1_calls_doctor():
    content = _INSTALL_PS1.read_text(encoding="utf-8")
    assert "doctor" in content, "install.ps1 must call 'ds doctor' for health check"


def test_both_install_scripts_follow_dream_studio_home():
    """They installed into ~/.dream-studio whatever DREAM_STUDIO_HOME said."""
    for script in (_INSTALL_SH, _INSTALL_PS1):
        content = script.read_text(encoding="utf-8")
        assert "DREAM_STUDIO_HOME" in content and "--home" in content, script.name
