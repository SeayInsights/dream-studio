"""The live probe worker against real Docker: the app starts inside the no-network container and is probed over loopback."""

from __future__ import annotations

import shutil

import pytest

from core.verified_runs.probe import Probe, ProbeSpec, run_probe
from tests.unit.test_verified_run_probe import APP

pytestmark = pytest.mark.install_check

_SPEC = ProbeSpec(
    start=("python", "app.py", "8000"),
    port=8000,
    probes=(
        Probe("home", "/"),
        Probe("secure-needs-auth", "/secure", requires_auth=True),
        Probe("boom", "/boom"),
        Probe("leak", "/leaky", requires_auth=True),
    ),
    ready_timeout_s=30,
    timeout_s=120,
)


def test_the_probe_runs_in_a_no_network_worker_and_finds_the_server_error_and_the_auth_bypass(
    tmp_path,
):
    assert shutil.which("docker"), "Docker is required for the probe worker"
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text(APP, encoding="utf-8")
    payload = run_probe(source, _SPEC, "tree-real")
    assert payload["ran"] and payload["ready"], payload
    statuses = {r["id"]: r["status"] for r in payload["results"]}
    assert statuses == {"home": 200, "secure-needs-auth": 401, "boom": 500, "leak": 200}, statuses
    assert not payload["passed"]
    assert any("server error 500" in f for f in payload["failures"])
    assert any("auth bypass" in f for f in payload["failures"])
    assert len(payload["failures"]) == 2  # the clean requests are not reported


def test_an_app_that_tries_the_network_from_the_worker_cannot_reach_it(tmp_path):
    assert shutil.which("docker"), "Docker is required for the probe worker"
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text(
        "import socket, sys\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 443), timeout=3).close(); reach = 'reached'\n"
        "except OSError:\n"
        "    reach = 'blocked'\n"
        "class H(BaseHTTPRequestHandler):\n"
        "    def log_message(self, *a): pass\n"
        "    def do_GET(self):\n"
        "        self.send_response(200 if reach == 'blocked' else 500); self.send_header('Content-Length','0'); self.end_headers()\n"
        "HTTPServer(('127.0.0.1', 8000), H).serve_forever()\n",
        encoding="utf-8",
    )
    spec = ProbeSpec(
        ("python", "app.py"), 8000, (Probe("net", "/"),), ready_timeout_s=30, timeout_s=120
    )
    payload = run_probe(source, spec, "tree-real")
    assert payload[
        "passed"
    ], payload  # 200 only if the worker blocked the app's own outbound connection
