"""The grader liveness probe: a provider that never answers is named in seconds.

Before this, a grader that hung cost the whole collect budget on every retry (up to half an
hour a role) and ended as a bare timeout. The probe asks one trivial question first.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest

from core.adapters import grader_runner
from core.work_orders import verify_graders


def _script(tmp_path, body: str) -> dict:
    path = tmp_path / "provider.py"
    path.write_text(body, encoding="utf-8")
    return {"command": sys.executable, "base_args": [str(path)], "prompt_via": "stdin"}


ANSWERS = "import sys; sys.stdin.read(); print('OK')"
HANGS = "import sys, time; sys.stdin.read(); time.sleep(60)"
CRASHES = "import sys; sys.stdin.read(); sys.stderr.write('Invalid API key\\nmore'); sys.exit(3)"
SILENT = "import sys; sys.stdin.read()"


def test_a_provider_that_answers_is_alive(tmp_path):
    outcome = grader_runner.probe_grader(_script(tmp_path, ANSWERS), timeout=20)
    assert outcome["ok"] is True


def test_a_provider_that_never_answers_is_named_quickly_with_causes_and_the_way_out(tmp_path):
    started = time.monotonic()
    outcome = grader_runner.probe_grader(_script(tmp_path, HANGS), timeout=2)
    assert time.monotonic() - started < 30
    assert outcome["ok"] is False and outcome["cause"] == "no_answer"
    for fragment in ("signed out", "network", "DS_GRADER_PROFILE_<ROLE>", "ds grader profiles"):
        assert fragment in outcome["message"]


def test_a_missing_provider_is_not_installed():
    outcome = grader_runner.probe_grader(
        {"command": "ds-no-such-provider-xyz", "prompt_via": "stdin"}
    )
    assert outcome["ok"] is False and outcome["cause"] == "not_installed"


def test_a_provider_that_exits_nonzero_reports_its_first_line(tmp_path):
    outcome = grader_runner.probe_grader(_script(tmp_path, CRASHES), timeout=20)
    assert outcome["cause"] == "exited"
    assert "Invalid API key" in outcome["message"] and "more" not in outcome["message"]


def test_a_provider_that_prints_nothing_is_empty_output(tmp_path):
    assert (
        grader_runner.probe_grader(_script(tmp_path, SILENT), timeout=20)["cause"] == "empty_output"
    )


def test_a_stub_is_not_probed(monkeypatch, tmp_path):
    stub = tmp_path / "stub.py"
    stub.write_text("raise SystemExit(9)", encoding="utf-8")
    monkeypatch.setenv("DS_GRADER_STUB", str(stub))
    assert grader_runner.probe_grader()["ok"] is True


@pytest.fixture
def hung_provider(monkeypatch, tmp_path):
    """Every role resolves to a provider that never answers; spawning a grader is forbidden."""
    profile = _script(tmp_path, HANGS)
    monkeypatch.setenv("DS_GRADER_PROBE", "on")
    monkeypatch.setenv("DS_GRADER_PROBE_TIMEOUT", "2")
    monkeypatch.delenv("DS_GRADER_STUB", raising=False)
    monkeypatch.delenv("DREAM_STUDIO_VERIFY_MOCK", raising=False)
    import config.grader_profiles as gp

    monkeypatch.setattr(gp, "resolve_grader_profile", lambda role=None, **k: dict(profile))

    def forbidden(*_a, **_k):
        raise AssertionError("a grader was spawned although its provider failed the probe")

    monkeypatch.setattr(verify_graders, "_spawn_grader", forbidden)
    return profile


def test_verify_does_not_spawn_graders_for_a_provider_that_failed_the_probe(hung_provider):
    started = time.monotonic()
    results = verify_graders._run_graders_parallel({"completion": "p", "quality": "p"})
    assert time.monotonic() - started < 30
    for role in ("completion", "quality"):
        assert results[role]["unreviewable"] is True
        assert results[role]["reason"] == "grader_probe_failed"
        assert "no answer" in results[role]["_grader_error"]


def test_probe_off_skips_the_probe(hung_provider, monkeypatch):
    monkeypatch.setenv("DS_GRADER_PROBE", "off")
    assert verify_graders._probe_unreachable_providers({"completion": hung_provider}) == {}


def test_shared_provider_is_probed_once(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("DS_GRADER_PROBE", "on")
    monkeypatch.setattr(
        grader_runner, "probe_grader", lambda profile=None, **k: calls.append(1) or {"ok": True}
    )
    profile = _script(tmp_path, ANSWERS)
    assert (
        verify_graders._probe_unreachable_providers({"a": profile, "b": dict(profile), "c": None})
        == {}
    )
    assert len(calls) == 1


def test_cli_probe_exits_nonzero_and_names_the_cause(monkeypatch, tmp_path):
    profile = _script(tmp_path, HANGS)
    monkeypatch.delenv("DS_GRADER_STUB", raising=False)
    argv = f'"{sys.executable}" "{profile["base_args"][0]}"'
    result = subprocess.run(
        [
            sys.executable,
            "interfaces/cli/ds.py",
            "grader",
            "probe",
            "--grader-profile",
            argv,
            "--timeout",
            "2",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 1
    payload = json.loads(result.stdout[result.stdout.index("{") :])
    assert payload["ok"] is False
    assert {o["cause"] for o in payload["probe"].values()} == {"no_answer"}


def test_profiles_output_says_how_to_change_the_choice():
    result = subprocess.run(
        [sys.executable, "interfaces/cli/ds.py", "grader", "profiles"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert "DS_GRADER_PROFILE_<ROLE>" in " ".join(
        json.loads(result.stdout[result.stdout.index("{") :])["change_with"]
    )
