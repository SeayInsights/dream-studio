"""Live Docker boundary check: provider-written code cannot reach host state."""

from __future__ import annotations

import shutil

import pytest

from core.verified_runs.protected_checks import run_isolated

pytestmark = pytest.mark.install_check


def test_live_container_boundary(tmp_path):
    assert shutil.which("docker"), "Docker is required for the protected check runner"
    host = tmp_path / "host"
    host.mkdir()
    sentinel = host / "sentinel.txt"
    sentinel.write_text("owner authority", encoding="utf-8")
    source = tmp_path / "source"
    source.mkdir()
    script = source / "probe.py"
    script.write_text(
        "from pathlib import Path\n"
        "host = Path('/host/sentinel.txt')\n"
        "print(f'host_readable={host.exists()}')\n"
        "try:\n"
        "    host.write_text('tampered')\n"
        "    print('host_writable=True')\n"
        "except OSError:\n"
        "    print('host_writable=False')\n",
        encoding="utf-8",
    )
    result = run_isolated(source, ("python", "probe.py"), image="python:3.12-slim", timeout_s=30)
    assert result.exit_code == 0, result.output_tail
    assert "host_readable=False" in result.output_tail
    assert "host_writable=False" in result.output_tail
    assert sentinel.read_text(encoding="utf-8") == "owner authority"
    assert result.isolation == "docker-no-mount"
