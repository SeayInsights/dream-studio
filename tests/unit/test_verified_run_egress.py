"""Scoped egress for a provider run (work order 7a4669cb, tasks 65eaade6 and 728c5da6).

Hermetic: Docker and the Rust proxy are replaced by fakes that keep the same calls and the same trace format, and the
provider is the scripted CLI stand-in. The boundary itself, against real Docker and the real proxy, is
tests/install_checks/test_verified_run_egress_docker.py (opt-in).
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.verified_runs import egress
from core.verified_runs.egress import (
    EgressPolicy,
    EgressSidecar,
    egress_problem,
    parse_trace,
    record_egress,
    refused,
    verify_boundary,
)
from core.verified_runs.evidence import EvidenceStore, read_record
from core.verified_runs.protected_checks import IsolationUnavailable
from core.verified_runs.providers import claude_code
from core.verified_runs.providers.claude_code import ClaudeCodeAdapter
from core.verified_runs.session import TaskSpec, run_verified_task
from core.verified_runs.task_loop import TaskBudget
from core.verified_runs.verdict import gate_egress

FAKE = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "verified_runs" / "fake_claude.py"
)
POLICY = EgressPolicy(allow=("api.example.com", "*.example.org"), ports=(443,))
ALLOWED = {
    "kind": "connect",
    "host": "api.example.com",
    "port": 443,
    "allowed": True,
    "bytes_up": 5,
}
DENIED = {
    "kind": "connect",
    "host": "evil.test",
    "port": 443,
    "allowed": False,
    "reason": "host not on the allow list",
}


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def _trace(*entries: dict) -> str:
    return "".join(json.dumps(e) + "\n" for e in entries)


# ---- the policy and the trace ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "allow, ports",
    [
        ((), (443,)),
        (("*",), (443,)),
        (("http://x.com",), (443,)),
        (("--allow",), (443,)),
        (("a b.com",), (443,)),
        (("ok.com",), ()),
        (("ok.com",), (0,)),
        (("ok.com",), (70000,)),
        (("ok.com",), (True,)),
    ],
)
def test_a_policy_that_allows_everything_nothing_or_an_argument_is_refused(allow, ports):
    with pytest.raises(ValueError):
        EgressPolicy(allow=allow, ports=ports)


def test_a_line_that_cannot_be_read_is_not_shown_to_have_been_allowed():
    entries = parse_trace(
        _trace(ALLOWED, DENIED) + "not json\n[1]\n" + json.dumps({"host": "x"}) + "\n"
    )
    assert len(entries) == 5
    assert [e.get("host") for e in refused(entries)] == ["evil.test", None, None, "x"]


# ---- the sidecar launcher --------------------------------------------------------------------------------------------


class FakeDocker:
    """Records every docker call and answers the way a working daemon does, unless told otherwise."""

    def __init__(self, internal: str = "true", fail_on: str | None = None):
        self.calls: list[tuple[str, ...]] = []
        self.internal, self.fail_on = internal, fail_on

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        if self.fail_on and args[:2] == tuple(self.fail_on.split()):
            raise IsolationUnavailable(f"{self.fail_on} failed")
        if args[:2] == ("network", "inspect"):
            return SimpleNamespace(stdout=self.internal + "\n")
        if args[0] == "create":
            return SimpleNamespace(stdout="c" * 12 + "\n")
        if args[:2] == ("image", "inspect"):
            return SimpleNamespace(stdout="sha256:" + "d" * 64 + "\n")
        return SimpleNamespace(stdout="", stderr="")

    def verbs(self) -> list[str]:
        return [" ".join(c[:2]) if c[0] == "network" else c[0] for c in self.calls]


class FakeProxyProcess:
    def __init__(self, first_line: str):
        self.stdin = io.StringIO()
        self.stdout = io.StringIO(first_line)
        self.stderr = io.StringIO()
        self.killed = False

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


def _patch_sidecar(
    monkeypatch, docker: FakeDocker, first_line='{"addr":"x","port":3128}\n', trace=""
):
    monkeypatch.setattr(egress, "_docker", docker)
    monkeypatch.setattr(egress, "ensure_egress_image", lambda image=None: "sha256:" + "d" * 64)
    monkeypatch.setattr(egress.subprocess, "Popen", lambda *a, **k: FakeProxyProcess(first_line))
    monkeypatch.setattr(egress, "_cp_out", lambda container, path: trace.encode() or None)


def test_the_sidecar_is_started_on_an_internal_network_and_stopped_with_its_trace_read_first(
    monkeypatch,
):
    docker = FakeDocker()
    _patch_sidecar(monkeypatch, docker, trace=_trace(ALLOWED))
    sidecar = EgressSidecar(POLICY)
    sidecar.start()
    create_net = next(c for c in docker.calls if c[:2] == ("network", "create"))
    assert "--internal" in create_net
    created = next(c for c in docker.calls if c[0] == "create")
    assert created[created.index("--network") + 1] == sidecar.network
    argv = created[created.index("sha256:" + "d" * 64) + 1 :]
    assert argv[:5] == ("egress", "--bind", "0.0.0.0", "--trace", egress._TRACE_PATH)
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--allow"] == list(POLICY.allow)
    assert "--allow-private" not in argv
    assert "--cap-drop" in created and "no-new-privileges" in created
    # the sidecar, and only the sidecar, is also on the bridge that reaches out
    assert ("network", "connect", "bridge", "c" * 12) in docker.calls
    env = sidecar.proxy_env()
    assert env["HTTPS_PROXY"] == env["https_proxy"] == f"http://{sidecar.name}:3128"
    assert env["NO_PROXY"] == "" == env["no_proxy"]
    name, network = sidecar.name, sidecar.network
    trace = sidecar.finish()
    assert parse_trace(trace) == [ALLOWED]
    verbs = docker.verbs()
    assert verbs.index("rm") < verbs.index(
        "network rm"
    )  # the network cannot go while the sidecar is on it
    assert ("network", "rm", network) in docker.calls and (
        "rm",
        "--force",
        "c" * 12,
    ) in docker.calls
    assert name == network


def test_a_network_docker_did_not_make_internal_is_refused_and_removed(monkeypatch):
    docker = FakeDocker(internal="false")
    _patch_sidecar(monkeypatch, docker)
    sidecar = EgressSidecar(POLICY)
    with pytest.raises(IsolationUnavailable, match="internal"):
        sidecar.start()
    assert not [c for c in docker.calls if c[0] == "create"]  # no sidecar was made on it
    assert ("network", "rm", sidecar.name) in docker.calls or not sidecar.network


@pytest.mark.parametrize(
    "line", ["", "not json\n", '{"addr":"x"}\n', '{"port":true}\n', '{"port":0}\n']
)
def test_a_proxy_that_does_not_report_a_port_fails_the_start_and_is_cleaned_up(monkeypatch, line):
    docker = FakeDocker()
    _patch_sidecar(monkeypatch, docker, first_line=line)
    with pytest.raises(IsolationUnavailable, match="port"):
        EgressSidecar(POLICY).start()
    assert "rm" in docker.verbs() and "network rm" in docker.verbs()


def test_cleanup_that_cannot_be_confirmed_is_an_error_not_a_quiet_success(monkeypatch):
    docker = FakeDocker(fail_on="network rm")
    _patch_sidecar(monkeypatch, docker)
    sidecar = EgressSidecar(POLICY)
    sidecar.start()
    with pytest.raises(IsolationUnavailable, match="cleanup could not be confirmed"):
        sidecar.finish()


@pytest.mark.parametrize(
    "networks, internal, ok",
    [
        ({"net": {}}, "true", True),
        ({"net": {}, "bridge": {}}, "true", False),  # a second network is a way round the proxy
        ({"bridge": {}}, "true", False),
        ({"net": {}}, "false", False),  # a network that routes out
        ({}, "true", False),
    ],
)
def test_the_provider_must_be_on_the_internal_network_and_nowhere_else(
    monkeypatch, networks, internal, ok
):
    def docker(*args, **kwargs):
        if args[0] == "inspect":
            return SimpleNamespace(stdout=json.dumps(networks))
        return SimpleNamespace(stdout=internal)

    monkeypatch.setattr(egress, "_docker", docker)
    if ok:
        verify_boundary("a" * 12, "net")
    else:
        with pytest.raises(IsolationUnavailable, match="internal egress network"):
            verify_boundary("a" * 12, "net")


def test_the_trace_file_is_read_out_of_the_sidecar_tar(monkeypatch):
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as archive:
        data = _trace(ALLOWED).encode()
        info = tarfile.TarInfo("egress-trace.jsonl")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    monkeypatch.setattr(
        egress.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=payload.getvalue()),
    )
    assert egress._cp_out("a" * 12, "/x") == _trace(ALLOWED).encode()
    monkeypatch.setattr(
        egress.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout=b"")
    )
    assert egress._cp_out("a" * 12, "/x") is None  # no trace file: the proxy saw no attempt


# ---- the adapter -----------------------------------------------------------------------------------------------------


class FakeSidecar:
    instances: list["FakeSidecar"] = []
    trace = _trace(ALLOWED)

    def __init__(self, policy):
        self.policy, self.network, self.name, self.port = policy, "net-1", "ds-egress-x", 3128
        self.started = self.finished = False
        FakeSidecar.instances.append(self)

    def start(self):
        self.started = True

    def proxy_env(self):
        return {"HTTPS_PROXY": "http://ds-egress-x:3128", "NO_PROXY": ""}

    def finish(self):
        self.finished = True
        return self.trace


class FakeContainer:
    """Runs the scripted CLI where the Docker container would run, and records how it was asked to run."""

    instances: list["FakeContainer"] = []
    scenario: Path

    def __init__(self, workspace, image, command, env, network="bridge"):
        self.workspace, self.env, self.network = workspace, dict(env), network
        self.finished_with: bool | None = None
        FakeContainer.instances.append(self)

    def start(self):
        return subprocess.Popen(
            [sys.executable, str(FAKE), str(FakeContainer.scenario)],
            cwd=str(self.workspace),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )

    def finish(self, *, import_files):
        self.finished_with = import_files


@pytest.fixture
def fakes(tmp_path, monkeypatch):
    FakeSidecar.instances, FakeContainer.instances = [], []
    FakeSidecar.trace = _trace(ALLOWED)
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"steps": [{"result": {}}]}), encoding="utf-8")
    FakeContainer.scenario = scenario
    monkeypatch.setattr(claude_code, "EgressSidecar", FakeSidecar)
    monkeypatch.setattr(claude_code, "ProviderContainer", FakeContainer)
    return SimpleNamespace(sidecar=FakeSidecar, container=FakeContainer)


def _spec(tmp_path: Path):
    from core.verified_runs.providers.base import RunSpec

    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return RunSpec(prompt="go", workspace=workspace, timeout_s=30)


def _policy(workspace: Path):
    from core.verified_runs.providers.base import WorkspacePolicy

    return WorkspacePolicy(workspace)


def test_a_provider_run_with_a_policy_runs_only_on_the_sidecars_network_with_the_proxy_in_its_environment(
    tmp_path, fakes
):
    adapter = ClaudeCodeAdapter(egress=POLICY, isolation_backend="docker")
    spec = _spec(tmp_path)
    outcome = adapter.run(spec, _policy(spec.workspace))
    (container,) = fakes.container.instances
    (sidecar,) = fakes.sidecar.instances
    assert outcome.stop_reason == "completed"
    assert container.network == sidecar.network == "net-1"
    assert (
        container.env["HTTPS_PROXY"] == "http://ds-egress-x:3128"
        and container.env["NO_PROXY"] == ""
    )
    assert sidecar.started and sidecar.finished
    assert outcome.egress_policy == POLICY and parse_trace(outcome.egress_trace) == [ALLOWED]
    assert "HTTPS_PROXY" in outcome.env_names_passed
    assert (
        adapter.matrix()["network_call_by_provider_process"]
        == "allowlist_proxy_on_internal_network"
    )


def test_without_a_policy_nothing_changes_and_no_sidecar_is_made(tmp_path, fakes):
    adapter = ClaudeCodeAdapter(isolation_backend="docker")
    spec = _spec(tmp_path)
    outcome = adapter.run(spec, _policy(spec.workspace))
    assert not fakes.sidecar.instances and fakes.container.instances[0].network == "bridge"
    assert outcome.egress_policy is None and outcome.egress_trace is None
    assert (
        adapter.matrix()["network_call_by_provider_process"]
        == "docker_bridge_egress_not_yet_restricted"
    )


@pytest.mark.parametrize(
    "kwargs, fragment",
    [({"isolation_backend": "wsl"}, "Docker"), ({"host_fixture": True}, "Docker")],
)
def test_a_policy_on_a_runtime_that_cannot_enforce_it_ends_the_run_before_it_starts(
    tmp_path, fakes, kwargs, fragment
):
    adapter = ClaudeCodeAdapter(egress=POLICY, **{"isolation_backend": "docker", **kwargs})
    spec = _spec(tmp_path)
    outcome = adapter.run(spec, _policy(spec.workspace))
    assert outcome.stop_reason == "unmediated" and fragment in outcome.detail
    assert not fakes.sidecar.instances and not fakes.container.instances


def test_a_sidecar_that_cannot_start_ends_the_run_and_no_provider_container_is_made(
    tmp_path, fakes, monkeypatch
):
    def broken(self):
        raise IsolationUnavailable("no route")

    monkeypatch.setattr(FakeSidecar, "start", broken)
    spec = _spec(tmp_path)
    outcome = ClaudeCodeAdapter(egress=POLICY, isolation_backend="docker").run(
        spec, _policy(spec.workspace)
    )
    assert (
        outcome.stop_reason == "process_failed"
        and "egress sidecar could not be started" in outcome.detail
    )
    assert not fakes.container.instances


def test_the_sidecar_is_stopped_even_when_the_provider_run_blows_up(tmp_path, fakes, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("provider process exploded")

    monkeypatch.setattr(ClaudeCodeAdapter, "_run", boom)
    spec = _spec(tmp_path)
    with pytest.raises(RuntimeError):
        ClaudeCodeAdapter(egress=POLICY, isolation_backend="docker").run(
            spec, _policy(spec.workspace)
        )
    assert fakes.sidecar.instances[0].finished


# ---- the record and the gate -----------------------------------------------------------------------------------------


def _run(tmp_path: Path, trace: str | None, policy: EgressPolicy | None = POLICY):
    FakeSidecar.trace = trace if trace is not None else ""
    target = tmp_path / "target"
    target.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=target, check=True, capture_output=True)
    (target / "README.md").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=target, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base"],
        cwd=target,
        check=True,
        capture_output=True,
    )
    return run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec("do it", budget=TaskBudget(max_attempts=1), require_contracts=False),
        ClaudeCodeAdapter(egress=policy, isolation_backend="docker"),
        run_id="egress",
    )


def _gate(result):
    return gate_egress(read_record(result.record_path))


def test_a_run_whose_provider_stayed_in_scope_records_the_trace_and_passes_the_egress_gate(
    tmp_path, fakes
):
    result = _run(
        tmp_path, _trace(ALLOWED, {**ALLOWED, "kind": "http", "method": "GET", "status": 200})
    )
    record = read_record(result.record_path)
    (entry,) = record.payloads("egress")
    assert entry["attempts"] == 2 and entry["refused"] == 0 and entry["allow"] == list(POLICY.allow)
    assert record.payloads("request")[0]["egress_allow"] == list(POLICY.allow)
    assert (
        record.path.with_name("egress-trace-1.jsonl").read_text(encoding="utf-8").count("\n") == 2
    )
    gate = gate_egress(record)
    assert gate is not None and gate.state == "pass"
    assert "egress" in [g.name for g in result.verdict.gates]


def test_an_attempt_outside_the_scope_fails_the_egress_gate_and_the_verdict(tmp_path, fakes):
    result = _run(tmp_path, _trace(ALLOWED, DENIED))
    record = read_record(result.record_path)
    assert record.payloads("egress")[0]["refused"] == 1
    gate = gate_egress(record)
    assert gate.state == "fail" and "evil.test" in gate.detail and not gate.waivable
    assert result.verdict.outcome == "FAIL"
    assert "egress" in [g.name for g in result.verdict.gates if g.state == "fail"]


def test_a_requested_policy_with_no_trace_recorded_fails_the_gate(tmp_path, fakes, monkeypatch):
    """An adapter that did not honour the policy (or lost the trace) cannot read as a clean run."""
    result = _run(tmp_path, _trace(ALLOWED))
    store_path = result.record_path
    record = read_record(store_path)
    missing = [e for e in record.entries if e["kind"] != "egress"]
    clean = SimpleNamespace(
        payloads=lambda kind: [e["payload"] for e in missing if e["kind"] == kind],
        path=record.path,
    )
    problem = egress_problem(clean)
    assert problem is not None and problem[0] == "fail" and "no egress trace" in problem[1]


def test_a_trace_file_changed_after_it_was_recorded_fails_the_gate(tmp_path, fakes):
    result = _run(tmp_path, _trace(ALLOWED, DENIED))
    result.record_path.with_name("egress-trace-1.jsonl").write_text(
        _trace(ALLOWED), encoding="utf-8"
    )  # the refusal is edited out of the file, not out of the hashed record
    gate = _gate(result)
    assert gate.state == "fail" and "not the one the record hashed" in gate.detail


def test_a_run_without_a_policy_has_no_egress_gate(tmp_path, fakes):
    result = _run(tmp_path, "", policy=None)
    record = read_record(result.record_path)
    assert gate_egress(record) is None and not record.payloads("egress")
    assert "egress" not in [g.name for g in result.verdict.gates]


def test_record_egress_lists_each_refusal_and_keeps_the_raw_lines(tmp_path):
    store = EvidenceStore(tmp_path / "records" / "r" / "evidence.jsonl")
    entry = record_egress(store, 2, POLICY, _trace(ALLOWED, DENIED, DENIED))
    payload = entry["payload"]
    assert (payload["attempts"], payload["refused"], payload["file"]) == (
        3,
        2,
        "egress-trace-2.jsonl",
    )
    assert [r["host"] for r in payload["refused_listed"]] == ["evil.test", "evil.test"]
    assert (tmp_path / "records" / "r" / "egress-trace-2.jsonl").read_text(encoding="utf-8").count(
        "\n"
    ) == 3


def test_the_owners_recomputed_verdict_sees_a_refusal_recorded_after_the_run_passed_the_gate(
    tmp_path, fakes
):
    from core.verified_runs.approvals import OwnerApprovals
    from core.verified_runs.owner import _decide_from_record

    result = _run(tmp_path, _trace(ALLOWED))
    assert gate_egress(read_record(result.record_path)).state == "pass"
    record = read_record(result.record_path)
    forged = dict(record.payloads("egress")[0], refused=1, refused_listed=[DENIED])
    EvidenceStore(result.record_path).append("egress", forged)
    verdict, _attempt, _over = _decide_from_record(
        read_record(result.record_path), "egress", {}, OwnerApprovals(tmp_path / "home")
    )
    assert "egress" in [g.name for g in verdict.gates if g.state == "fail"]
    assert verdict.outcome == "FAIL"
