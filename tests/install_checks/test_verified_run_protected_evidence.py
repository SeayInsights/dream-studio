"""Live Docker boundary check: provider-written code cannot reach host state, and cannot write through to the source.

The unit tests replace ``run_isolated`` with a host-run double, so this is the only test that exercises the real
container. It writes through the paths a regression would open: the workspace the check runs in (a read-write bind
mount of the source there would let a check change the owner's files) and the network. A probe at a path nothing
mounts, as an earlier version of this check used, passes whether or not the boundary holds.
"""

from __future__ import annotations

import shutil

import pytest

from core.verified_runs.protected_checks import run_isolated

pytestmark = pytest.mark.install_check

_PROBE = """\
import socket
from pathlib import Path

for name in ("workspace_marker.txt", "probe.py"):
    target = Path("/workspace") / name
    try:
        target.write_text("written by the check")
        print(f"workspace_write_{name}=True")
    except OSError:
        print(f"workspace_write_{name}=False")
try:
    Path("/etc/studio-probe").write_text("x")
    print("root_fs_writable=True")
except OSError:
    print("root_fs_writable=False")
try:
    socket.create_connection(("1.1.1.1", 53), timeout=3).close()
    print("network_reachable=True")
except OSError:
    print("network_reachable=False")
"""


def test_live_container_boundary(tmp_path):
    assert shutil.which("docker"), "Docker is required for the protected check runner"
    source = tmp_path / "source"
    source.mkdir()
    probe = source / "probe.py"
    probe.write_text(_PROBE, encoding="utf-8")
    result = run_isolated(source, ("python", "probe.py"), image="python:3.12-slim", timeout_s=60)
    assert result.exit_code == 0, result.output_tail
    # What the check saw: it could not write anywhere it should not, and had no network.
    assert "workspace_write_workspace_marker.txt=False" in result.output_tail
    assert "workspace_write_probe.py=False" in result.output_tail
    assert "root_fs_writable=False" in result.output_tail
    assert "network_reachable=False" in result.output_tail
    # What the host saw: nothing came back through the source it was copied from.
    assert not (source / "workspace_marker.txt").exists()
    assert probe.read_text(encoding="utf-8") == _PROBE
    assert result.isolation == "docker-no-mount"
