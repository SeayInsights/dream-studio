"""The live API probe worker (work order 7a4669cb, task 1836a1a8).

Hermetic: the worker's Docker run is replaced by running the same runner program on the host against a stub app, so the
runner, the judging, the evidence and the gate are the real code. The real worker is
tests/install_checks/test_verified_run_probe_docker.py (opt-in).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from core.verified_runs import probe as probe_mod
from core.verified_runs.evidence import read_record
from core.verified_runs.probe import Probe, ProbeSpec, judge, run_probe
from core.verified_runs.protected_checks import IsolatedRun, IsolationUnavailable
from core.verified_runs.providers.claude_code import ClaudeCodeAdapter
from core.verified_runs.session import TaskSpec, run_verified_task
from core.verified_runs.task_loop import TaskBudget
from core.verified_runs.verdict import gate_probe

FAKE = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "verified_runs" / "fake_claude.py"
)
RUNNER = Path(probe_mod.__file__).with_name("probe_runner.py")

APP = textwrap.dedent("""
    import sys
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def reply(self, code):
            self.send_response(code); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"ok")
        def do_GET(self):
            if self.path == "/boom": return self.reply(500)
            if self.path == "/secure": return self.reply(200 if self.headers.get("Authorization") else 401)
            if self.path == "/leaky": return self.reply(200)  # claims to need auth, never checks
            return self.reply(200)

    if len(sys.argv) > 2:
        print("x" * int(sys.argv[2]), flush=True)  # a chatty app must not block on its own output
    HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
    """)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text(APP, encoding="utf-8")
    return source


def spec_for(port: int, *probes: Probe, extra=()) -> ProbeSpec:
    return ProbeSpec(
        start=(sys.executable, "app.py", str(port), *extra),
        port=port,
        probes=probes,
        ready_timeout_s=15,
        timeout_s=60,
    )


GOOD = (
    Probe("home", "/"),
    Probe("secure-needs-auth", "/secure", requires_auth=True),
    Probe(
        "secure-with-auth", "/secure", headers={"Authorization": "Bearer x"}, expect_status=(200,)
    ),
)


@pytest.fixture
def host_worker(monkeypatch):
    """The worker without Docker: run the runner program on the host in the source folder, as the container would."""

    def run_isolated(source, argv, *, image, timeout_s, extra_files, max_output, **_):
        files = {target: host for host, target in extra_files.items()}
        runner, plan = files[argv[1]], files[argv[2]]
        done = subprocess.run(
            [sys.executable, str(runner), str(plan)],
            cwd=str(source),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        return IsolatedRun(done.returncode, False, done.stdout[-max_output:], len(done.stdout), 0.1)

    monkeypatch.setattr(probe_mod, "run_isolated", run_isolated)


# ---- the spec --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "build",
    [
        lambda: Probe("", "/"),
        lambda: Probe("a", "no-slash"),
        lambda: Probe("a", "/a b"),
        lambda: Probe("a", "/", method="TRACE"),
        lambda: Probe("a", "/", headers={"Authorization": "x"}, requires_auth=True),
        lambda: Probe("a", "/", headers={"cookie": "x"}, requires_auth=True),
        lambda: Probe("a", "/", requires_auth=True, expect_status=(401,)),
        lambda: ProbeSpec((), 80, (Probe("a", "/"),)),
        lambda: ProbeSpec(("x",), 0, (Probe("a", "/"),)),
        lambda: ProbeSpec(("x",), 80, ()),
        lambda: ProbeSpec(("x",), 80, (Probe("a", "/"), Probe("a", "/b"))),
        lambda: ProbeSpec(("x",), 80, (Probe("a", "/"),), timeout_s=0),
    ],
)
def test_a_spec_that_cannot_test_what_it_claims_is_refused(build):
    with pytest.raises(ValueError):
        build()


def test_a_spec_round_trips_from_json():
    spec = ProbeSpec.from_json(
        {
            "start": ["python", "app.py"],
            "port": 8000,
            "probes": [{"id": "a", "path": "/x", "method": "post", "requires_auth": True}],
        }
    )
    assert spec.probes[0].method == "POST" and spec.probes[0].requires_auth
    with pytest.raises(ValueError):
        ProbeSpec.from_json([])


# ---- judging ---------------------------------------------------------------------------------------------------------


def _report(*statuses, ready=True):
    return {
        "ready": ready,
        "app_exit": None,
        "app_output_tail": "",
        "results": [{"id": i, "status": s, "error": None if s else "OSError"} for i, s in statuses],
    }


def test_judge_names_each_way_a_planned_request_can_fail():
    spec = ProbeSpec(
        ("x",),
        80,
        (
            Probe("ok", "/"),
            Probe("err", "/e"),
            Probe("bypass", "/b", requires_auth=True),
            Probe("refused", "/r", requires_auth=True),
            Probe("redirect", "/l", requires_auth=True),
            Probe("wrong", "/w", expect_status=(200,)),
            Probe("silent", "/s"),
            Probe("missing", "/m"),
        ),
    )
    report = _report(
        ("ok", 200),
        ("err", 503),
        ("bypass", 204),
        ("refused", 401),
        ("redirect", 302),
        ("wrong", 404),
        ("silent", None),
    )
    failures = judge(spec, report)
    assert [f.split(":")[0].split("(")[-1].rstrip(")") for f in failures] == [
        "err",
        "bypass",
        "wrong",
        "silent",
        "missing",
    ]
    assert "server error 503" in failures[0] and "auth bypass" in failures[1]
    assert "expected one of [200]" in failures[2] and "no response" in failures[3]
    assert "no result was reported" in failures[4]


def test_an_app_that_never_came_up_fails_with_what_it_printed():
    spec = ProbeSpec(("x",), 80, (Probe("a", "/"),))
    failures = judge(
        spec, {"ready": False, "app_exit": 1, "app_output_tail": "ImportError: no module x"}
    )
    assert len(failures) == 1 and "ImportError" in failures[0] and "exit 1" in failures[0]


# ---- the runner and the worker ---------------------------------------------------------------------------------------


def test_a_clean_app_passes_every_planned_request(tmp_path, host_worker):
    payload = run_probe(make_source(tmp_path), spec_for(free_port(), *GOOD), "tree1")
    assert payload["passed"] and payload["failures"] == [] and payload["ready"]
    assert {r["id"]: r["status"] for r in payload["results"]} == {
        "home": 200,
        "secure-needs-auth": 401,
        "secure-with-auth": 200,
    }
    assert payload["tree_hash"] == "tree1" and payload["isolation"] == "docker-no-network"


def test_a_server_error_and_an_auth_bypass_fail_the_probe(tmp_path, host_worker):
    spec = spec_for(
        free_port(), Probe("boom", "/boom"), Probe("leak", "/leaky", requires_auth=True), *GOOD
    )
    payload = run_probe(make_source(tmp_path), spec, "tree1")
    assert not payload["passed"]
    text = " | ".join(payload["failures"])
    assert "server error 500" in text and "auth bypass" in text and len(payload["failures"]) == 2


def test_an_app_that_prints_a_lot_does_not_hang_the_probe(tmp_path, host_worker):
    payload = run_probe(
        make_source(tmp_path), spec_for(free_port(), *GOOD, extra=("3000000",)), "tree1"
    )
    assert payload["passed"], payload["failures"]


def test_an_app_that_exits_at_start_fails_and_says_why(tmp_path, host_worker):
    source = make_source(tmp_path)
    (source / "app.py").write_text(
        "raise SystemExit('boot failed: missing config')\n", encoding="utf-8"
    )
    payload = run_probe(source, spec_for(free_port(), *GOOD), "tree1")
    assert not payload["passed"] and "boot failed" in payload["failures"][0]


@pytest.mark.parametrize(
    "result, fragment",
    [
        (IsolatedRun(None, True, "", 0, 1.0), "did not finish"),
        (IsolatedRun(1, False, "Traceback boom", 14, 1.0), "worker failed"),
        (IsolatedRun(0, False, "not json at all", 15, 1.0), "worker failed"),
    ],
)
def test_a_worker_that_did_not_report_is_a_failed_probe_never_a_pass(
    tmp_path, monkeypatch, result, fragment
):
    monkeypatch.setattr(probe_mod, "run_isolated", lambda *a, **k: result)
    payload = run_probe(make_source(tmp_path), spec_for(1234, *GOOD), "t")
    assert not payload["passed"] and fragment in payload["failures"][0]


def test_a_worker_that_could_not_start_is_a_failed_probe_never_a_pass(tmp_path, monkeypatch):
    def refuse(*a, **k):
        raise IsolationUnavailable("no docker")

    monkeypatch.setattr(probe_mod, "run_isolated", refuse)
    payload = run_probe(make_source(tmp_path), spec_for(1234, *GOOD), "t")
    assert (
        not payload["passed"] and payload["ran"] is False and "no docker" in payload["failures"][0]
    )


# ---- the run and the gate --------------------------------------------------------------------------------------------


def _run(tmp_path: Path, app_text: str | None, spec: ProbeSpec | None):
    target = tmp_path / "target"
    target.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=target, check=True, capture_output=True)
    (target / "app.py").write_text(app_text or APP, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=target, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base"],
        cwd=target,
        check=True,
        capture_output=True,
    )
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"steps": [{"result": {}}]}), encoding="utf-8")
    adapter = ClaudeCodeAdapter(
        executable=(sys.executable, str(FAKE), str(scenario)), host_fixture=True
    )
    return run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("do it", budget=TaskBudget(max_attempts=1), require_contracts=False, probe=spec),
        adapter,
        run_id="probe",
    )


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def test_a_passing_probe_is_recorded_against_the_tree_and_the_gate_passes(tmp_path, host_worker):
    result = _run(tmp_path, None, spec_for(free_port(), *GOOD))
    record = read_record(result.record_path)
    (entry,) = record.payloads("probe")
    assert entry["tree_hash"] == record.tree_hash and entry["passed"]
    assert record.payloads("request")[0]["probe"] == [
        "home",
        "secure-needs-auth",
        "secure-with-auth",
    ]
    gate = gate_probe(record)
    assert gate.state == "pass"
    assert "live_probe" in [g.name for g in result.verdict.gates]


def test_a_probe_failure_fails_the_gate_the_run_and_cannot_be_waived(tmp_path, host_worker):
    spec = spec_for(free_port(), Probe("boom", "/boom"), *GOOD)
    result = _run(tmp_path, None, spec)
    gate = gate_probe(read_record(result.record_path))
    assert gate.state == "fail" and "server error 500" in gate.detail and not gate.waivable
    assert result.verdict.outcome == "FAIL"


def test_a_requested_probe_with_no_result_fails_the_gate(tmp_path, host_worker):
    result = _run(tmp_path, None, spec_for(free_port(), *GOOD))
    record = read_record(result.record_path)
    from types import SimpleNamespace

    bare = SimpleNamespace(
        payloads=lambda kind: [] if kind == "probe" else record.payloads(kind),
        tree_hash=record.tree_hash,
    )
    gate = gate_probe(bare)
    assert gate.state == "fail" and "no live probe result" in gate.detail


def test_a_probe_for_another_tree_does_not_count(tmp_path, host_worker):
    result = _run(tmp_path, None, spec_for(free_port(), *GOOD))
    record = read_record(result.record_path)
    from types import SimpleNamespace

    stale = [dict(p, tree_hash="other") for p in record.payloads("probe")]
    swapped = SimpleNamespace(
        payloads=lambda kind: stale if kind == "probe" else record.payloads(kind),
        tree_hash=record.tree_hash,
    )
    assert gate_probe(swapped).state == "fail"


def test_a_run_with_no_probe_spec_has_no_probe_gate(tmp_path):
    result = _run(tmp_path, None, None)
    record = read_record(result.record_path)
    assert gate_probe(record) is None and not record.payloads("probe")
    assert "live_probe" not in [g.name for g in result.verdict.gates]


def test_the_owners_recomputed_verdict_sees_a_failed_probe_recorded_after_the_run_passed_the_gate(
    tmp_path, host_worker
):
    from core.verified_runs.approvals import OwnerApprovals
    from core.verified_runs.evidence import EvidenceStore
    from core.verified_runs.owner import _decide_from_record

    result = _run(tmp_path, None, spec_for(free_port(), *GOOD))
    record = read_record(result.record_path)
    assert gate_probe(record).state == "pass"
    forged = dict(record.payloads("probe")[0], passed=False, failures=["server error 500"])
    EvidenceStore(result.record_path).append("probe", forged)
    verdict, _attempt, _over = _decide_from_record(
        read_record(result.record_path), "probe", {}, OwnerApprovals(tmp_path / "home")
    )
    assert "live_probe" in [g.name for g in verdict.gates if g.state == "fail"]
    assert verdict.outcome == "FAIL"
