"""The HTTP run API authenticates callers and separates worker and owner powers."""

from __future__ import annotations

import os

import pytest
from types import SimpleNamespace
from fastapi.testclient import TestClient

from integrations.mcp import auth
from integrations.run_api.app import build_app
from interfaces.cli.commands import verified_run


def _client(tmp_path):
    home = tmp_path / "studio"
    client = TestClient(build_app(dream_studio_home=home))
    return client, home


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_capabilities_require_auth_and_return_a_versioned_envelope(tmp_path):
    client, home = _client(tmp_path)
    denied = client.get("/api/v1/capabilities")
    assert denied.status_code == 401
    assert not home.exists()
    token, _ = auth.ensure_token(home)
    response = client.get("/api/v1/capabilities", headers=_bearer(token))
    assert response.status_code == 200
    body = response.json()
    assert body["api_version"] == 1 and body["ok"] is True
    assert "provider_capabilities" in body["data"]
    expected = "wsl" if os.name == "nt" else "docker"
    assert body["data"]["default_provider_isolation"] == expected
    assert body["data"]["default_check_isolation"] == expected


def test_read_client_cannot_start_or_approve_a_run(tmp_path):
    client, home = _client(tmp_path)
    token = auth.add_client("reader", capabilities=["verified_run:read"], dream_studio_home=home)
    headers = _bearer(token)
    assert client.get("/api/v1/runs", headers=headers).status_code == 200
    assert client.post("/api/v1/runs", headers=headers, json={}).status_code == 403
    assert (
        client.post(
            "/api/v1/runs/r1/approve",
            headers=headers,
            json={"gate": "duplicates", "confirmed": True},
        ).status_code
        == 403
    )
    assert not (home / "verified-runs").exists()


def test_start_identity_cannot_issue_owner_approval(tmp_path):
    client, home = _client(tmp_path)
    token = auth.add_client("worker", capabilities=["verified_run:start"], dream_studio_home=home)
    headers = _bearer(token)
    assert (
        client.post(
            "/api/v1/runs/r1/approve",
            headers=headers,
            json={"gate": "duplicates", "confirmed": True},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/runs/r1/promote", headers=headers, json={"confirmed": True}
        ).status_code
        == 403
    )
    response = client.post(
        "/api/v1/runs",
        headers=headers,
        json={
            "repo": str(tmp_path / "not-a-repo"),
            "request": "edit",
            "provider": "claude",
            "model": "sonnet",
            "criteria": [],
        },
    )
    assert response.status_code == 422
    assert not (home / "verified-runs").exists()


def test_no_named_identity_can_hold_start_and_approval(tmp_path):
    with pytest.raises(ValueError, match="cannot hold both"):
        auth.add_client(
            "collapsed",
            capabilities=["verified_run:start", "verified_run:approve"],
            dream_studio_home=tmp_path,
        )


def test_start_rejects_unbounded_budget_before_running_provider(tmp_path):
    client, home = _client(tmp_path)
    token = auth.add_client("worker", capabilities=["verified_run:start"], dream_studio_home=home)
    response = client.post(
        "/api/v1/runs",
        headers=_bearer(token),
        json={
            "repo": str(tmp_path),
            "request": "edit",
            "provider": "claude",
            "model": "sonnet",
            "criteria": ["file exists"],
            "max_tokens": 999999999,
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
    assert not (home / "verified-runs").exists()


def test_serve_defaults_to_loopback_and_initializes_auth(tmp_path, monkeypatch):
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser()
    verified_run.register(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(["verified-run", "serve", "--port", "8774"])
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: calls.append((app, options)))
    assert verified_run.dispatch(args, dream_studio_home=tmp_path) == 0
    assert calls[0][1]["host"] == "127.0.0.1"
    assert calls[0][1]["port"] == 8774
    assert auth.read_token(tmp_path)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.8", "example.com"])
def test_serve_refuses_a_listener_outside_loopback(host):
    import argparse

    parser = argparse.ArgumentParser()
    verified_run.register(parser.add_subparsers(dest="command", required=True))
    with pytest.raises(SystemExit):
        parser.parse_args(["verified-run", "serve", "--host", host])


def test_start_passes_bounded_spec_to_engine_without_promoting(tmp_path, monkeypatch):
    import core.verified_runs.session as session

    client, home = _client(tmp_path)
    token = auth.add_client("worker", capabilities=["verified_run:start"], dream_studio_home=home)
    captured = []

    def fake_run(repo, run_home, spec, adapter, **options):
        captured.append((repo, run_home, spec, adapter, options))
        return SimpleNamespace(
            run_id="r1",
            head="a" * 64,
            view=SimpleNamespace(as_dict=lambda: {"run_status": "complete"}),
            verdict=SimpleNamespace(outcome="UNVERIFIED"),
        )

    monkeypatch.setattr(session, "run_verified_task", fake_run)
    response = client.post(
        "/api/v1/runs",
        headers=_bearer(token),
        json={
            "repo": str(tmp_path),
            "request": "add function",
            "provider": "claude",
            "model": "sonnet",
            "criteria": ["unit test passes"],
            "checks": [{"id": "unit", "argv": ["python", "-m", "pytest", "test_app.py"]}],
            "provider_isolation": "wsl",
            "check_isolation": "wsl",
            "wsl_distro": "Ubuntu",
        },
    )
    assert response.status_code == 200
    assert response.json()["data"]["verdict"] == "UNVERIFIED"
    assert captured[0][2].checks[0].check_id == "unit"
    assert captured[0][3].isolation_backend == "wsl"
    assert captured[0][3].wsl_distro == "Ubuntu"
    assert captured[0][2].check_backend == "wsl"
    assert captured[0][2].wsl_distro == "Ubuntu"
    assert captured[0][2].budget.max_tokens == 20000
    assert captured[0][4]["promote_on_pass"] is False


def test_start_defaults_to_host_contained_runtime(tmp_path, monkeypatch):
    import core.verified_runs.session as session

    client, home = _client(tmp_path)
    token = auth.add_client("worker", capabilities=["verified_run:start"], dream_studio_home=home)
    captured = []

    def fake_run(_repo, _run_home, spec, adapter, **_options):
        captured.append((spec.check_backend, adapter.isolation_backend))
        return SimpleNamespace(
            run_id="r1",
            head="a" * 64,
            view=SimpleNamespace(as_dict=lambda: {"run_status": "complete"}),
            verdict=SimpleNamespace(outcome="UNVERIFIED"),
        )

    monkeypatch.setattr(session, "run_verified_task", fake_run)
    response = client.post(
        "/api/v1/runs",
        headers=_bearer(token),
        json={
            "repo": str(tmp_path),
            "request": "add function",
            "provider": "claude",
            "model": "sonnet",
            "criteria": ["unit test passes"],
        },
    )
    assert response.status_code == 200
    expected = "wsl" if os.name == "nt" else "docker"
    assert captured == [(expected, expected)]


def test_start_rejects_malformed_provider_isolation_before_running(tmp_path):
    client, home = _client(tmp_path)
    token = auth.add_client("worker", capabilities=["verified_run:start"], dream_studio_home=home)
    response = client.post(
        "/api/v1/runs",
        headers=_bearer(token),
        json={
            "repo": str(tmp_path),
            "request": "edit",
            "provider": "claude",
            "model": "sonnet",
            "criteria": ["file exists"],
            "provider_isolation": [],
        },
    )
    assert response.status_code == 422
    assert "provider_isolation" in response.json()["error"]["message"]


def test_api_refuses_a_docker_check_image_with_wsl_checks(tmp_path):
    client, home = _client(tmp_path)
    token = auth.add_client("worker", capabilities=["verified_run:start"], dream_studio_home=home)
    response = client.post(
        "/api/v1/runs",
        headers=_bearer(token),
        json={
            "repo": str(tmp_path),
            "request": "edit",
            "provider": "claude",
            "model": "sonnet",
            "criteria": ["unit test passes"],
            "check_isolation": "wsl",
            "check_image": "custom",
        },
    )
    assert response.status_code == 422
    assert "Docker check image" in response.json()["error"]["message"]


def test_owner_endpoints_refuse_unknown_runs_even_with_owner_scope(tmp_path):
    client, home = _client(tmp_path)
    token = auth.add_client(
        "owner",
        capabilities=["verified_run:approve", "verified_run:promote"],
        dream_studio_home=home,
    )
    headers = _bearer(token)
    approval = client.post(
        "/api/v1/runs/missing/approve",
        headers=headers,
        json={"gate": "duplicates", "confirmed": True},
    )
    promotion = client.post(
        "/api/v1/runs/missing/promote", headers=headers, json={"confirmed": True}
    )
    assert approval.status_code == promotion.status_code == 409
    assert approval.json()["error"]["code"] == "owner_action_refused"


def test_auth_is_checked_before_body_and_bad_json_has_api_envelope(tmp_path):
    client, home = _client(tmp_path)
    anonymous = client.post("/api/v1/runs", content="{")
    assert anonymous.status_code == 401
    token = auth.add_client("worker", capabilities=["verified_run:start"], dream_studio_home=home)
    malformed = client.post("/api/v1/runs", headers=_bearer(token), content="{")
    assert malformed.status_code == 400
    assert malformed.json()["error"]["code"] == "invalid_json"


def test_invalid_query_and_unknown_route_use_api_envelope(tmp_path):
    client, home = _client(tmp_path)
    token, _ = auth.ensure_token(home)
    headers = _bearer(token)
    invalid = client.get("/api/v1/runs/r1?cursor=abc", headers=headers)
    missing = client.get("/api/v1/no-such-route", headers=headers)
    assert invalid.status_code == 422 and invalid.json()["api_version"] == 1
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"


def test_owner_actions_reject_unknown_flags_and_malformed_anchor(tmp_path):
    client, home = _client(tmp_path)
    token = auth.add_client(
        "owner",
        capabilities=["verified_run:approve", "verified_run:promote"],
        dream_studio_home=home,
    )
    headers = _bearer(token)
    forced = client.post(
        "/api/v1/runs/r1/promote", headers=headers, json={"confirmed": True, "force": True}
    )
    malformed = client.post(
        "/api/v1/runs/r1/approve",
        headers=headers,
        json={"gate": "duplicates", "confirmed": True, "anchor": {}},
    )
    assert forced.status_code == malformed.status_code == 422
    assert forced.json()["error"]["code"] == "invalid_request"
