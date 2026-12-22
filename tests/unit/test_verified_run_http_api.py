"""The HTTP run API authenticates callers and separates worker and owner powers."""

from __future__ import annotations

import pytest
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


def test_read_client_cannot_start_or_approve_a_run(tmp_path):
    client, home = _client(tmp_path)
    token = auth.add_client("reader", capabilities=["verified_run:read"], dream_studio_home=home)
    headers = _bearer(token)
    assert client.get("/api/v1/runs", headers=headers).status_code == 200
    assert client.post("/api/v1/runs", headers=headers, json={}).status_code == 403
    assert client.post("/api/v1/runs/r1/approve", headers=headers,
                       json={"gate": "duplicates", "confirmed": True}).status_code == 403
    assert not (home / "verified-runs").exists()


def test_start_identity_cannot_issue_owner_approval(tmp_path):
    client, home = _client(tmp_path)
    token = auth.add_client("worker", capabilities=["verified_run:start"], dream_studio_home=home)
    headers = _bearer(token)
    assert client.post("/api/v1/runs/r1/approve", headers=headers,
                       json={"gate": "duplicates", "confirmed": True}).status_code == 403
    assert client.post("/api/v1/runs/r1/promote", headers=headers,
                       json={"confirmed": True}).status_code == 403
    response = client.post("/api/v1/runs", headers=headers, json={
        "repo": str(tmp_path / "not-a-repo"), "request": "edit", "provider": "claude",
        "model": "sonnet", "criteria": [],
    })
    assert response.status_code == 422
    assert not (home / "verified-runs").exists()


def test_no_named_identity_can_hold_start_and_approval(tmp_path):
    with pytest.raises(ValueError, match="cannot hold both"):
        auth.add_client("collapsed", capabilities=["verified_run:start", "verified_run:approve"],
                        dream_studio_home=tmp_path)


def test_start_rejects_unbounded_budget_before_running_provider(tmp_path):
    client, home = _client(tmp_path)
    token = auth.add_client("worker", capabilities=["verified_run:start"], dream_studio_home=home)
    response = client.post("/api/v1/runs", headers=_bearer(token), json={
        "repo": str(tmp_path), "request": "edit", "provider": "claude", "model": "sonnet",
        "criteria": ["file exists"], "max_tokens": 999999999,
    })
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
