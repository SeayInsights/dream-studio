"""ds verified-run: the entry point, with the scripted CLI stand-in as the provider (work order e35ea1de)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.verified_runs.providers import claude_code
from core.verified_runs.providers.claude_code import ClaudeCodeAdapter
from core.verified_runs.runtime_defaults import default_isolation_backend
from core.verified_runs.session import TaskSpec
from interfaces.cli.commands import verified_run as cmd

ROOT = Path(__file__).resolve().parents[2]
FAKE = ROOT / "tests" / "fixtures" / "verified_runs" / "fake_claude.py"


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return done.stdout.strip()


@pytest.fixture
def target(tmp_path) -> Path:
    path = tmp_path / "target"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("x\n", encoding="utf-8")
    git(path, "add", "-A")
    git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    return path


def parse(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    cmd.register(parser.add_subparsers(dest="command", required=True))
    args = list(argv)
    if args and args[0] == "start":
        if "--provider" not in args:
            args.extend(("--provider", "claude"))
        if "--model" not in args:
            args.extend(("--model", "sonnet"))
        if "--criterion" not in args:
            args.extend(("--criterion", "The requested change passes its named check"))
    return parser.parse_args(["verified-run", *args])


def test_contained_runtime_defaults_follow_host_and_explicit_selection():
    assert default_isolation_backend("nt") == "wsl"
    assert default_isolation_backend("posix") == "docker"
    args = parse("start", "--repo", "repo", "--request", "make a change")
    expected = "wsl" if os.name == "nt" else "docker"
    assert args.provider_isolation == args.check_isolation == expected
    assert TaskSpec(request="make a change").check_backend == expected
    assert ClaudeCodeAdapter().isolation_backend == expected
    explicit = parse(
        "start",
        "--repo",
        "repo",
        "--request",
        "make a change",
        "--provider-isolation",
        "docker",
        "--check-isolation",
        "docker",
    )
    assert explicit.provider_isolation == explicit.check_isolation == "docker"


def test_start_accepts_explicit_wsl_provider_isolation():
    args = parse(
        "start",
        "--repo",
        "repo",
        "--request",
        "make a change",
        "--provider-isolation",
        "wsl",
        "--wsl-distro",
        "Ubuntu",
    )
    assert args.provider_isolation == "wsl" and args.wsl_distro == "Ubuntu"


def test_start_passes_wsl_provider_to_the_managed_engine(tmp_path, monkeypatch, capsys):
    import core.verified_runs.session as session
    from core.verified_runs.isolation import IsolationError

    chosen = []

    def stopped_before_provider(_repo, _home, _spec, adapter, **_options):
        chosen.append((adapter.isolation_backend, adapter.wsl_distro))
        raise IsolationError("fixture stopped before provider execution")

    monkeypatch.setattr(session, "run_verified_task", stopped_before_provider)
    result = cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(tmp_path),
            "--request",
            "make a change",
            "--provider-isolation",
            "wsl",
            "--wsl-distro",
            "Ubuntu",
            "--no-duplicate-check",
            "--runs-home",
            str(tmp_path / "runs"),
        )
    )
    assert result == 1 and chosen == [("wsl", "Ubuntu")]
    assert "fixture stopped" in capsys.readouterr().err


def test_start_passes_the_fast_clone_choice_to_the_task_spec(tmp_path, monkeypatch, capsys):
    import core.verified_runs.session as session
    from core.verified_runs.isolation import IsolationError

    chosen = []

    def stopped_before_provider(_repo, _home, spec, _adapter, **_options):
        chosen.append(spec.fast_clone)
        raise IsolationError("fixture stopped before provider execution")

    monkeypatch.setattr(session, "run_verified_task", stopped_before_provider)
    for extra in ([], ["--fast-clone"]):
        cmd.dispatch(
            parse(
                "start",
                "--repo",
                str(tmp_path),
                "--request",
                "make a change",
                "--no-duplicate-check",
                "--runs-home",
                str(tmp_path / "runs"),
                *extra,
            )
        )
    capsys.readouterr()
    assert chosen == [False, True]  # off unless asked for


def test_start_accepts_wsl_check_isolation():
    args = parse(
        "start",
        "--repo",
        "repo",
        "--request",
        "test",
        "--check-isolation",
        "wsl",
        "--wsl-distro",
        "Ubuntu",
    )
    assert args.check_isolation == "wsl" and args.wsl_distro == "Ubuntu"


@pytest.mark.parametrize(
    ("command", "failure_output", "timed_out"),
    [
        (
            "definitely_missing_studio_check_command",
            "bwrap: execvp definitely_missing_studio_check_command: No such file or directory",
            False,
        ),
        (
            "python -m definitely_missing_studio_check_module",
            "/usr/bin/python3: No module named definitely_missing_studio_check_module",
            False,
        ),
        ("python -m pytest", "", True),
    ],
)
def test_missing_wsl_check_command_stops_before_provider_attempt(
    target, tmp_path, monkeypatch, command, failure_output, timed_out
):
    import core.verified_runs.protected_checks as protected_checks
    import core.verified_runs.session as session
    import core.verified_runs.wsl_checks as wsl_checks

    provider_calls = []
    monkeypatch.setattr(
        ClaudeCodeAdapter,
        "run",
        lambda *args, **kwargs: provider_calls.append((args, kwargs)),
    )
    selected = []

    def check_runtime(source, argv, *, distro, timeout_s, max_output=4000, output_observer=None):
        assert source != target
        stage = (
            "runtime"
            if "import pytest, hypothesis" in argv
            else "collection" if "--collect-only" in argv else "selected"
        )
        selected.append(stage)
        failed = stage == "selected"
        if failed and output_observer is not None:
            output_observer(failure_output)
        return SimpleNamespace(
            timed_out=failed and timed_out,
            exit_code=None if failed and timed_out else 1 if failed else 0,
            output_tail=failure_output if failed else "ready",
        )

    monkeypatch.setattr(wsl_checks, "run_isolated_wsl", check_runtime)
    monkeypatch.setattr(session, "preflight_isolation", protected_checks.preflight_isolation)
    home = tmp_path / "runs-home"
    result = cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(target),
            "--request",
            "repair the project",
            "--check-isolation",
            "wsl",
            "--check",
            f"smoke={command}",
            "--no-contracts",
            "--no-duplicate-check",
            "--runs-home",
            str(home),
        )
    )
    assert result == 1 and selected == ["runtime", "collection", "selected"]
    assert not provider_calls
    assert not (home / "runs").exists() or not any((home / "runs").iterdir())
    assert not (home / "records").exists()


def use_scenario(monkeypatch, tmp_path: Path, steps: list[dict]) -> None:
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({"steps": steps}), encoding="utf-8")

    class ContainedFixture(ClaudeCodeAdapter):
        def run(self, *args, **kwargs):
            outcome = super().run(*args, **kwargs)
            # This scripted CLI fixture stands in for a brokered provider. The
            # real host fixture is deliberately refused by the admission gate.
            outcome.isolation = "brokered-api"
            return outcome

    monkeypatch.setattr(
        claude_code,
        "ClaudeCodeAdapter",
        lambda **_kwargs: ContainedFixture(
            executable=(sys.executable, str(FAKE), str(scenario)), host_fixture=True
        ),
    )


def write_step(rid: str, path: Path, text: str) -> dict:
    return {
        "request": {"id": rid, "tool": "Write", "input": {"file_path": str(path)}},
        "on_allow": [{"write": {"path": str(path), "text": text}}],
        "on_deny": [],
    }


FINISH = [
    {
        "emit": {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
        }
    },
    {"result": {}},
]


def test_capabilities_say_what_the_interface_does_and_does_not_need_and_touch_nothing(tmp_path):
    home = tmp_path / "studio-home"
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "interfaces.cli.ds",
            "--home",
            str(home),
            "verified-run",
            "capabilities",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull},
    )
    assert done.returncode == 0, done.stderr[-2000:]
    envelope = json.loads(done.stdout)
    assert envelope["command"] == "capabilities" and envelope["ok"] is True
    data = envelope["data"]
    assert data["interface_version"] == cmd.INTERFACE_VERSION
    assert set(data["commands"]) == {
        "capabilities",
        "start",
        "list",
        "show",
        "approve",
        "promote",
        "marker",
        "serve",
    }
    assert {"Dream Command", "the agent and skill catalog", "any Claude hook"} <= set(
        data["standalone"]["does_not_require"]
    )
    assert "codex" in data["providers_not_implemented"] and "codex" not in data["providers"]
    assert data["languages_analysed"] == ["python"]
    assert not home.exists(), "reading the capabilities created a studio home"


@pytest.mark.parametrize(
    "extra, fragment",
    [
        (["--provider", "codex"], "no adapter yet"),
        (["--provider", "nope"], "unknown provider"),
        (["--check", "no-equals-sign"], "needs ID=COMMAND"),
        (["--check-isolation", "wsl", "--check-image", "custom"], "Docker check image"),
    ],
)
def test_a_request_the_interface_cannot_honour_is_refused_with_the_reason_and_runs_nothing(
    tmp_path, target, capsys, extra, fragment
):
    args = parse(
        "start",
        "--repo",
        str(target),
        "--request",
        "x",
        "--model",
        "sonnet",
        "--criterion",
        "x works",
        "--runs-home",
        str(tmp_path / "h"),
        *([] if "--provider" in extra else ["--provider", "claude"]),
        *extra,
    )
    assert cmd.dispatch(args) == 2
    assert fragment in capsys.readouterr().err
    assert not (tmp_path / "h").exists()


def test_start_runs_a_task_prints_its_review_and_the_head_and_exits_by_the_verdict(
    tmp_path, target, monkeypatch, capsys
):
    home = tmp_path / "h"
    before = git(target, "rev-parse", "main")
    use_scenario(
        monkeypatch,
        tmp_path,
        [write_step("w1", home / "runs" / "R00000000000" / "x.py", "x = 1\n"), *FINISH],
    )
    monkeypatch.setattr("uuid.uuid4", lambda: type("U", (), {"hex": "R" + "0" * 31})())
    code = cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(target),
            "--request",
            "add x",
            "--provider",
            "claude",
            "--model",
            "sonnet",
            "--criterion",
            "x exists",
            "--runs-home",
            str(home),
            "--no-contracts",
            "--no-duplicate-check",
            "--max-attempts",
            "1",
        )
    )
    out = capsys.readouterr().out
    assert code == 1, "no check was given, so the verdict is not a pass"
    assert "UNVERIFIED" in out and "head: " in out and "promoted: no" in out
    assert (home / "records" / "R00000000000" / "evidence.jsonl").is_file()
    assert git(target, "rev-parse", "main") == before
    assert (home / "runs" / "R00000000000" / "x.py").read_text(encoding="utf-8") == "x = 1\n"


def test_list_and_show_read_a_recorded_run_and_an_anchor_that_does_not_match_marks_it_tampered(
    tmp_path, target, monkeypatch, capsys
):
    home = tmp_path / "h"
    use_scenario(monkeypatch, tmp_path, FINISH)
    cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(target),
            "--request",
            "r",
            "--provider",
            "claude",
            "--model",
            "sonnet",
            "--criterion",
            "run completes",
            "--runs-home",
            str(home),
            "--no-contracts",
            "--no-duplicate-check",
            "--max-attempts",
            "1",
        )
    )
    capsys.readouterr()
    assert cmd.dispatch(parse("list", "--runs-home", str(home), "--json")) == 0
    rows = json.loads(capsys.readouterr().out)["data"]
    assert len(rows) == 1 and rows[0]["record"] == "complete" and rows[0]["verdict"] == "UNVERIFIED"
    run_id = rows[0]["run_id"]
    assert cmd.dispatch(parse("show", run_id, "--runs-home", str(home), "--json")) == 0
    shown_data = json.loads(capsys.readouterr().out)["data"]
    shown = shown_data["run"]
    assert shown["run_status"] == "complete"
    assert shown_data["events"] and shown_data["next_cursor"] == len(shown_data["events"])
    assert (
        cmd.dispatch(
            parse(
                "show",
                run_id,
                "--runs-home",
                str(home),
                "--json",
                "--cursor",
                str(shown_data["next_cursor"]),
            )
        )
        == 0
    )
    followed = json.loads(capsys.readouterr().out)["data"]
    assert followed["events"] == [] and followed["next_cursor"] == shown_data["next_cursor"]
    # A record that does not match its anchor is an error for a script, not a successful read: exit 3, as approve and
    # promote exit for a tampered record, and no run data in the machine-readable answer.
    status = cmd.dispatch(
        parse("show", run_id, "--runs-home", str(home), "--anchor", "0" * 64, "--json")
    )
    answer = json.loads(capsys.readouterr().out)
    assert status == 3 and answer["ok"] is False and answer["data"] is None
    assert answer["error"]["code"] == "evidence_tampered"
    assert "does not match the anchor" in answer["error"]["message"]


def test_show_for_an_unknown_run_is_a_usage_error(tmp_path, capsys):
    assert cmd.dispatch(parse("show", "nope", "--runs-home", str(tmp_path))) == 2
    assert "no record for run" in capsys.readouterr().err


def test_a_check_given_as_pytest_runs_this_interpreters_pytest_and_a_bad_quote_is_refused():
    check = cmd.parse_check("unit=pytest tests/a.py -k 'x y'")
    assert check.check_id == "unit" and check.argv[:3] == (sys.executable, "-m", "pytest")
    assert "tests/a.py" in check.argv and "x y" in check.argv
    with pytest.raises(ValueError):
        cmd.parse_check("=pytest")


GOOD_FILES = {
    "x.py": "def f():\n    return 1\n",
    "test_x.py": "from x import f\n\n\ndef test_f():\n    assert f() == 1\n",
}


def run_good(tmp_path, target, monkeypatch, capsys, *flags: str):
    tmp_path.mkdir(parents=True, exist_ok=True)
    home = tmp_path / "h"
    steps = [
        write_step(f"w{i}", home / "runs" / "G00000000000" / name, text)
        for i, (name, text) in enumerate(GOOD_FILES.items())
    ]
    use_scenario(monkeypatch, tmp_path, [*steps, *FINISH])
    monkeypatch.setattr("uuid.uuid4", lambda: type("U", (), {"hex": "G" + "0" * 31})())
    code = cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(target),
            "--request",
            "add f",
            "--provider",
            "claude",
            "--model",
            "sonnet",
            "--criterion",
            "f returns one",
            "--runs-home",
            str(home),
            "--check",
            "unit=pytest test_x.py",
            "--check-isolation",
            "docker",
            "--max-attempts",
            "1",
            *flags,
        )
    )
    return code, capsys.readouterr().out, home


def test_a_passing_task_exits_zero_and_moves_the_target_only_when_asked_to(
    tmp_path, target, monkeypatch, capsys
):
    before = git(target, "rev-parse", "main")
    code, out, home = run_good(tmp_path, target, monkeypatch, capsys, "--no-contracts")
    assert code == 0 and "VERDICT\n  PASS for tree" in out and "promoted: no" in out
    assert git(target, "rev-parse", "main") == before


def test_cli_only_consumer_sees_buggy_result_and_cannot_promote_it(
    tmp_path, target, monkeypatch, capsys
):
    home = tmp_path / "h"
    run_id = "B00000000000"
    before = git(target, "rev-parse", "main")
    use_scenario(
        monkeypatch,
        tmp_path,
        [
            write_step("w1", home / "runs" / run_id / "x.py", "def f():\n    return 0\n"),
            write_step(
                "w2",
                home / "runs" / run_id / "test_x.py",
                "from x import f\n\n\ndef test_f():\n    assert f() == 1\n",
            ),
            *FINISH,
        ],
    )
    monkeypatch.setattr("uuid.uuid4", lambda: type("U", (), {"hex": "B" + "0" * 31})())
    code = cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(target),
            "--request",
            "add f",
            "--provider",
            "claude",
            "--model",
            "sonnet",
            "--criterion",
            "f returns one",
            "--runs-home",
            str(home),
            "--check",
            "unit=pytest test_x.py",
            "--check-isolation",
            "docker",
            "--no-contracts",
            "--max-attempts",
            "1",
        )
    )
    assert code == 1 and "FAIL" in capsys.readouterr().out
    assert cmd.dispatch(parse("list", "--runs-home", str(home), "--json")) == 0
    assert json.loads(capsys.readouterr().out)["data"][0]["verdict"] == "FAIL"
    assert cmd.dispatch(parse("show", run_id, "--runs-home", str(home), "--json")) == 0
    shown = json.loads(capsys.readouterr().out)["data"]
    assert shown["run"]["sections"]["verdict"]["outcome"] == "FAIL"
    assert cmd.dispatch(parse("promote", run_id, "--runs-home", str(home), "--yes")) == 1
    refusal = capsys.readouterr().err
    assert "verdict FAIL" in refusal and "checks" in refusal
    assert git(target, "rev-parse", "main") == before


def test_promote_moves_the_target_to_the_commit_that_was_verified(
    tmp_path, target, monkeypatch, capsys
):
    before = git(target, "rev-parse", "main")
    code, out, home = run_good(tmp_path, target, monkeypatch, capsys, "--no-contracts", "--promote")
    after = git(target, "rev-parse", "main")
    assert code == 0 and after != before and f"promoted: {after}" in out
    assert git(target, "show", "main:x.py") == GOOD_FILES["x.py"].strip()


def test_a_promotion_refused_after_the_run_still_prints_the_run_and_exits_nonzero(
    tmp_path, target, monkeypatch, capsys
):
    """Fifth review, C7: a dirty target raised out of ``start --promote`` after the paid run, hiding the run id."""
    (target / "README.md").write_text("uncommitted\n", encoding="utf-8")
    before = git(target, "rev-parse", "main")
    code, out, home = run_good(tmp_path, target, monkeypatch, capsys, "--no-contracts", "--promote")
    assert code == 1
    assert "run: G00000000000" in out and "head: " in out
    assert "PROMOTION REFUSED" in out and "uncommitted" in out and "promoted: no" in out
    assert git(target, "rev-parse", "main") == before


def test_the_printed_head_is_the_records_head(tmp_path, target, monkeypatch, capsys):
    from core.verified_runs.evidence import read_record

    code, out, home = run_good(tmp_path, target, monkeypatch, capsys, "--no-contracts")
    head = read_record(home / "records" / "G00000000000" / "evidence.jsonl").chain.head
    assert f"head: {head}" in out


def test_contracts_are_required_unless_waived_by_the_flag_and_a_skipped_duplicate_search_is_unverified(
    tmp_path, target, monkeypatch, capsys
):
    code, out, _ = run_good(tmp_path / "a", target, monkeypatch, capsys)
    assert code == 1 and "contracts: unverified" in out
    code, out, _ = run_good(
        tmp_path / "b", target, monkeypatch, capsys, "--no-contracts", "--no-duplicate-check"
    )
    assert code == 1 and "duplicates: unverified: the duplicate check was not run" in out


def test_a_record_rewritten_during_the_run_stops_it_with_a_message_and_exit_three(
    tmp_path, target, monkeypatch, capsys
):
    import core.verified_runs.session as session
    from core.verified_runs.evidence import EvidenceTampered

    def rewritten(*args, **kwargs):
        raise EvidenceTampered("the record was rewritten")

    monkeypatch.setattr(session, "run_verified_task", rewritten)
    use_scenario(monkeypatch, tmp_path, FINISH)
    before = git(target, "rev-parse", "main")
    code = cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(target),
            "--request",
            "add x",
            "--provider",
            "claude",
            "--model",
            "sonnet",
            "--criterion",
            "x exists",
            "--runs-home",
            str(tmp_path / "h"),
            "--no-contracts",
            "--no-duplicate-check",
        )
    )
    err = capsys.readouterr().err
    assert code == 3 and "nothing was promoted" in err and "untrusted" in err
    assert git(target, "rev-parse", "main") == before


def test_runs_live_under_the_dream_studio_home_the_environment_names(tmp_path, monkeypatch):
    """`ds --home X` sets DREAM_STUDIO_HOME; a run must not be written into the real home instead."""
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(tmp_path / "named-home"))
    args = parse("list")
    assert cmd.runs_home(args, None) == tmp_path / "named-home" / "verified-runs"
    explicit = parse("list", "--runs-home", str(tmp_path / "chosen"))
    assert cmd.runs_home(explicit, None) == tmp_path / "chosen"


def _start_capturing_the_task(tmp_path, monkeypatch, capsys, *extra: str):
    """Run ``start`` up to the provider call; return (code, adapter.egress seen, spec.probe seen, stderr)."""
    import core.verified_runs.session as session
    from core.verified_runs.isolation import IsolationError

    egress_seen = []
    probe_seen = []

    def stop(_repo, _home, spec, adapter, **_options):
        egress_seen.append(adapter.egress)
        probe_seen.append(spec.probe)
        raise IsolationError("fixture stopped before provider execution")

    monkeypatch.setattr(session, "run_verified_task", stop)
    code = cmd.dispatch(
        parse(
            "start",
            "--repo",
            str(tmp_path),
            "--request",
            "make a change",
            "--provider-isolation",
            "docker",
            "--check-isolation",
            "docker",
            "--no-duplicate-check",
            "--runs-home",
            str(tmp_path / "runs"),
            *extra,
        )
    )
    return code, egress_seen, probe_seen, capsys.readouterr().err


def test_start_holds_the_provider_to_the_egress_hosts_it_was_given(tmp_path, monkeypatch, capsys):
    code, seen, _, _ = _start_capturing_the_task(tmp_path, monkeypatch, capsys)
    assert seen == [None]  # no restriction unless asked for
    code, seen, _, _ = _start_capturing_the_task(
        tmp_path,
        monkeypatch,
        capsys,
        "--egress-allow",
        "api.example.com",
        "--egress-allow",
        "*.example.org",
        "--egress-port",
        "8443",
    )
    assert code == 1 and seen[0].allow == ("api.example.com", "*.example.org")
    assert seen[0].ports == (8443,) and seen[0].allow_private is False


@pytest.mark.parametrize(
    "extra, fragment",
    [
        (["--egress-allow", "*"], "not an allowed host pattern"),
        (["--egress-allow", "a b"], "not an allowed host pattern"),
        (["--egress-port", "443"], "at least one allowed host"),
        (["--egress-allow", "ok.com", "--provider-isolation", "wsl"], "only for the Docker"),
    ],
)
def test_an_egress_policy_that_cannot_be_honoured_is_refused_before_anything_runs(
    tmp_path, monkeypatch, capsys, extra, fragment
):
    code, seen, _, err = _start_capturing_the_task(tmp_path, monkeypatch, capsys, *extra)
    assert code == 2 and seen == [] and fragment in err


def test_start_hands_the_probe_spec_file_to_the_task(tmp_path, monkeypatch, capsys):
    code, _, seen, _ = _start_capturing_the_task(tmp_path, monkeypatch, capsys)
    assert seen == [None]  # no probe unless asked for
    plan = tmp_path / "probe.json"
    plan.write_text(
        json.dumps(
            {
                "start": ["python", "app.py"],
                "port": 8000,
                "probes": [
                    {"id": "home", "path": "/"},
                    {"id": "a", "path": "/a", "requires_auth": True},
                ],
            }
        ),
        encoding="utf-8",
    )
    code, _, seen, _ = _start_capturing_the_task(
        tmp_path, monkeypatch, capsys, "--probe-spec", str(plan)
    )
    assert code == 1 and [p.id for p in seen[0].probes] == ["home", "a"] and seen[0].port == 8000


@pytest.mark.parametrize(
    "content, extra, fragment",
    [
        (None, [], "not usable"),
        ("not json", [], "not usable"),
        ('{"start": [], "port": 80, "probes": []}', [], "start command"),
        (
            '{"start": ["x"], "port": 80, "probes": [{"id": "a", "path": "/"}]}',
            ["--check-isolation", "wsl"],
            "Docker worker",
        ),
    ],
)
def test_a_probe_spec_that_cannot_run_is_refused_before_anything_runs(
    tmp_path, monkeypatch, capsys, content, extra, fragment
):
    plan = tmp_path / "probe.json"
    if content is not None:
        plan.write_text(content, encoding="utf-8")
    code, _, seen, err = _start_capturing_the_task(
        tmp_path, monkeypatch, capsys, "--probe-spec", str(plan), *extra
    )
    assert code == 2 and seen == [] and fragment in err
