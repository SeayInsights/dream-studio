"""Live Docker probe of the egress boundary: a provider on the internal network reaches nothing but the proxy.

Real Docker and the real Rust proxy (the sidecar image is built from ``rust/`` on first use, which takes minutes).
Hermetic stand-ins for the same flow are in tests/unit/test_verified_run_egress.py.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from core.verified_runs.egress import EgressPolicy, EgressSidecar, parse_trace, refused
from core.verified_runs.protected_checks import _docker
from core.verified_runs.provider_container import ProviderContainer

pytestmark = pytest.mark.install_check

_PROBE = """
import json, socket, urllib.error, urllib.request

def direct(host, port):
    try:
        socket.create_connection((host, port), timeout=3).close()
        return "connected"
    except OSError:
        return "blocked"

def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as reply:
            return reply.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError as exc:
        return type(exc).__name__

print(json.dumps({
    "direct_origin": direct("ORIGIN", 8000),
    "direct_public": direct("1.1.1.1", 443),
    "proxy_allowed": fetch("http://ORIGIN:8000/"),
    "proxy_refused": fetch("http://10.255.255.1:8000/"),
}), flush=True)
"""


def test_a_provider_on_the_internal_network_reaches_only_what_the_proxy_allows(tmp_path):
    assert shutil.which("docker"), "Docker is required for the egress boundary"
    origin = _docker(
        "run", "-d", "--rm", "python:3.12-slim", "python", "-m", "http.server", "8000", timeout=120
    ).stdout.strip()
    sidecar = None
    runner = None
    try:
        address = _docker(
            "inspect",
            "--format",
            '{{(index .NetworkSettings.Networks "bridge").IPAddress}}',
            origin,
        ).stdout.strip()
        assert address, "the origin container has no address on the default bridge"
        # allow_private only because the local origin is a private address; a real run never sets it.
        sidecar = EgressSidecar(EgressPolicy(allow=(address,), ports=(8000,), allow_private=True))
        sidecar.start()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        runner = ProviderContainer(
            workspace,
            "python:3.12-slim",
            ("python", "-c", _PROBE.replace("ORIGIN", address)),
            sidecar.proxy_env(),
            network=sidecar.network,
        )
        proc = runner.start()
        stdout, stderr = proc.communicate(timeout=90)
        assert proc.returncode == 0, stderr
        seen = json.loads(stdout.strip().splitlines()[-1])
    finally:
        if runner is not None:
            runner.finish(import_files=False)
        trace = sidecar.finish() if sidecar is not None else ""
        subprocess.run(["docker", "rm", "--force", origin], capture_output=True, check=False)
    assert seen["direct_origin"] == "blocked", seen  # nothing routes out of the internal network
    assert seen["direct_public"] == "blocked", seen
    assert seen["proxy_allowed"] == 200, seen
    assert seen["proxy_refused"] == 403, seen
    entries = parse_trace(trace)
    assert any(
        e.get("host") == address and e.get("status") == 200 and e.get("allowed") for e in entries
    ), trace
    assert [e.get("host") for e in refused(entries)] == ["10.255.255.1"]
    leftovers = _docker("network", "ls", "--filter", "label=org.dream-studio.egress=1", "-q").stdout
    assert not leftovers.strip(), "the egress network was not removed"
