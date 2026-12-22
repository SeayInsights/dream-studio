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
    args = _args("start", "--repo", str(tmp_path / "not-a-repo"), "--request", "edit code")
    assert verified_run.dispatch(args, dream_studio_home=home) == 2
    assert "criterion" in capsys.readouterr().err.lower()
    assert not (home / "verified-runs").exists()


def test_list_json_uses_null_when_a_run_has_no_verdict(tmp_path, monkeypatch, capsys):
    home = tmp_path / "runs"
    record = home / "records" / "run-one" / "evidence.jsonl"
    record.parent.mkdir(parents=True)
    record.write_text("", encoding="utf-8")
    monkeypatch.setattr(verified_run, "_view_for", lambda *_: SimpleNamespace(
        sections={}, run_status="incomplete", request="write code"))
    assert verified_run._list(home, True) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["verdict"] is None
