"""The deterministic gate runner remains available without a workflow command."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from core.gates.pre_push import PrePushReport, main
from interfaces.cli.ds import build_parser


def test_studio_cli_has_no_workflow_command():
    parser = build_parser()
    commands = next(action for action in parser._actions if action.dest == "command")
    assert "workflow" not in commands.choices


def test_direct_gate_runner_uses_selected_project_manifest(tmp_path: Path):
    project = tmp_path / "project"
    manifest = project / ".dream-studio" / "pre-push.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("gates: []\n", encoding="utf-8")
    report = PrePushReport(overall_passed=True, gates=[])
    with patch("core.gates.pre_push.run_pre_push_gates", return_value=report) as run:
        assert main(["--repo", str(project)]) == 0
    run.assert_called_once_with(manifest_path=manifest, repo_root=project)


def test_direct_gate_runner_refuses_missing_manifest(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    with patch("core.gates.pre_push.run_pre_push_gates") as run:
        assert main(["--repo", str(project)]) == 2
    run.assert_not_called()


def test_direct_gate_runner_accepts_explicit_manifest(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    manifest = tmp_path / "declared.yaml"
    manifest.write_text("gates: []\n", encoding="utf-8")
    report = PrePushReport(overall_passed=True, gates=[])
    with patch("core.gates.pre_push.run_pre_push_gates", return_value=report) as run:
        assert main(["--repo", str(project), "--manifest", str(manifest)]) == 0
    run.assert_called_once_with(manifest_path=manifest, repo_root=project)
