"""First-run setup does not restore the retired provider hook integration."""

from __future__ import annotations

import json

from interfaces.cli import setup_diagnostics, setup_hooks, setup_main
from interfaces.cli.setup_shared import StepResult


def test_apply_keeps_existing_provider_settings_untouched(tmp_path, monkeypatch):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("", encoding="utf-8")
    settings = tmp_path / "settings.json"
    original = '{"hooks":{"UserPromptSubmit":[{"hooks":[{"command":"user hook"}]}]}}\n'
    settings.write_text(original, encoding="utf-8")
    monkeypatch.setattr(setup_main, "REQUIREMENTS", requirements)
    monkeypatch.setattr(setup_hooks, "SETTINGS_JSON", settings)

    for name in (
        "step_python_version",
        "step_local_adapter_excludes",
        "step_venv_and_deps",
        "step_memory_init",
        "step_analytics_bootstrap",
        "step_first_run_marker",
    ):
        monkeypatch.setattr(setup_main, name, lambda name=name: StepResult(name, True))

    assert setup_main.main(["--apply"]) == 0
    assert settings.read_text(encoding="utf-8") == original
    assert not (tmp_path / "hooks").exists()


def test_check_json_does_not_require_a_hook_template(tmp_path, monkeypatch, capsys):
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("", encoding="utf-8")
    monkeypatch.setattr(setup_diagnostics, "REQUIREMENTS", requirements)
    monkeypatch.setattr(
        setup_diagnostics, "step_python_version", lambda emit=False: StepResult("Python", True)
    )
    monkeypatch.setattr(
        setup_diagnostics, "_schema_compatibility_report", lambda: {"blocked": False}
    )
    monkeypatch.setattr(
        setup_diagnostics,
        "_local_adapter_exclude_report",
        lambda: {"available": True, "missing_patterns": []},
    )

    assert setup_diagnostics._check_only_json() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ready_for_apply"] is True
    assert "hooks.json" not in {item["label"] for item in report["files"]}
