"""The public verified-run interface has stable fail-closed JSON behavior."""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

from interfaces.cli.commands import verified_run


def _args(*words):
    parser = argparse.ArgumentParser()
    verified_run.register(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(["verified-run", *words])


def test_start_without_acceptance_criteria_refuses_before_creating_a_workspace(tmp_path, capsys):
    home = tmp_path / "home"
    args = _args(
        "start",
        "--repo",
        str(tmp_path / "not-a-repo"),
        "--request",
        "edit code",
        "--provider",
        "claude",
        "--model",
        "sonnet",
    )
    assert verified_run.dispatch(args, dream_studio_home=home) == 2
    assert "criterion" in capsys.readouterr().err.lower()
    assert not (home / "verified-runs").exists()


def test_list_json_uses_null_when_a_run_has_no_verdict(tmp_path, monkeypatch, capsys):
    home = tmp_path / "runs"
    record = home / "records" / "run-one" / "evidence.jsonl"
    record.parent.mkdir(parents=True)
    record.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        verified_run,
        "_view_for",
        lambda *_: SimpleNamespace(sections={}, run_status="incomplete", request="write code"),
    )
    assert verified_run._list(home, True) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["interface_version"] == 2
    assert envelope["command"] == "list"
    assert envelope["data"][0]["verdict"] is None


def test_capabilities_handshake_has_one_versioned_envelope(capsys):
    assert verified_run.dispatch(_args("capabilities")) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["interface_version"] == 2
    assert envelope["command"] == "capabilities"
    assert envelope["ok"] is True and envelope["error"] is None
    assert "providers" in envelope["data"]


def test_unknown_interface_version_refuses_before_any_state_change(tmp_path, capsys):
    home = tmp_path / "home"
    args = _args("--interface-version", "99", "capabilities")
    assert verified_run.dispatch(args, dream_studio_home=home) == 2
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["error"]["code"] == "unsupported_interface_version"
    assert not home.exists()


def test_show_json_is_one_envelope_with_run_identity(capsys):
    view = SimpleNamespace(as_dict=lambda: {"tree_hash": None, "sections": {"verdict": None}})
    verified_run._emit(view, True, command="show", metadata={"run_id": "run-one"})
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["command"] == "show"
    assert envelope["data"]["run_id"] == "run-one"
    assert envelope["data"]["run"]["sections"]["verdict"] is None


def test_marker_json_preserves_unreadable_state(tmp_path, capsys):
    path = tmp_path / "plain"
    path.mkdir()
    assert verified_run.dispatch(_args("marker", str(path), "--json")) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["command"] == "marker"
    assert envelope["data"]["status"] == "not_managed"


def test_start_json_refusal_is_machine_readable(tmp_path, capsys):
    args = _args(
        "start",
        "--repo",
        str(tmp_path / "missing"),
        "--request",
        "edit",
        "--provider",
        "claude",
        "--model",
        "sonnet",
        "--json",
    )
    assert verified_run.dispatch(args, dream_studio_home=tmp_path / "home") == 2
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["error"]["code"] == "invalid_request"


def test_owner_actions_have_json_refusals(tmp_path, capsys):
    for command in ("approve", "promote"):
        words = [command, "missing-run", "--yes", "--json"]
        if command == "approve":
            words += ["--gate", "duplicates"]
        assert verified_run.dispatch(_args(*words), dream_studio_home=tmp_path) == 1
        envelope = json.loads(capsys.readouterr().out)
        assert envelope["command"] == command
        assert envelope["error"]["code"] == "owner_action_refused"


def test_capabilities_name_codex_gap_without_claiming_complete_capture():
    data = verified_run.capabilities()
    assert data["provider_capabilities"]["codex"]["approval"] == "unavailable"
    assert data["provider_capabilities"]["claude"]["approval"] == "controlled"
    assert any("codex" in gap.lower() for gap in data["coverage_gaps"])


def test_version_two_public_json_contract_guard():
    """Removing or retyping a required field needs a deliberate major-version edit."""
    assert verified_run.INTERFACE_VERSION == 2
    envelope = verified_run._envelope("show", data={"run_id": "r", "run": {}})
    assert set(envelope) == {"interface_version", "command", "ok", "data", "error"}
    assert envelope["interface_version"] == 2
    assert isinstance(envelope["ok"], bool)
    capabilities = verified_run.capabilities()
    required = {
        "interface_version",
        "commands",
        "providers",
        "provider_capabilities",
        "coverage_gaps",
        "standalone",
        "evidence",
        "limits",
    }
    assert required <= set(capabilities)
    assert isinstance(capabilities["commands"], list)
    assert isinstance(capabilities["provider_capabilities"], dict)
