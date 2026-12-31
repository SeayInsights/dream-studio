"""The local Rust gate runs on the same paths the Rust workflow watches, and on nothing else."""

from __future__ import annotations

from pathlib import Path

import pytest

from core.gates import rust_local
from core.gates.rust_local import triggers, watched_patterns

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "rust.yml"


@pytest.fixture(scope="module")
def patterns() -> list[str]:
    return watched_patterns(WORKFLOW.read_text(encoding="utf-8"))


def test_the_patterns_are_the_workflows_pull_request_paths(patterns):
    # The workflow's own file and every other workflow (the kernel dependency gate reads them all
    # for the cargo commands that compile the shipped binary) are watched, by one glob.
    assert "rust/**" in patterns and ".github/workflows/**" in patterns
    workflows = [".github/workflows/rust.yml", ".github/workflows/ci.yml"]
    assert triggers(workflows, patterns) == workflows
    assert patterns[-1] == "!rust/**/*.md"


def test_a_rust_source_file_triggers_the_gate(patterns):
    assert triggers(["rust/ds-doors/src/close.rs"], patterns) == ["rust/ds-doors/src/close.rs"]


def test_a_python_file_the_workflow_watches_triggers_it(patterns):
    assert triggers(["core/verified_runs/native.py"], patterns) == ["core/verified_runs/native.py"]


def test_a_docs_only_change_under_rust_does_not(patterns):
    assert triggers(["rust/README.md", "rust/ds-doors/NOTES.md"], patterns) == []


def test_an_unrelated_file_does_not(patterns):
    assert triggers(["docs/guide.md", "tests/unit/test_x.py", "core/other.py"], patterns) == []


def test_a_single_star_does_not_cross_a_directory():
    assert triggers(["core/a/b.py"], ["core/*.py"]) == []
    assert triggers(["core/a.py"], ["core/*.py"]) == ["core/a.py"]


def test_the_workflow_without_a_pull_request_trigger_is_an_error():
    with pytest.raises(ValueError):
        watched_patterns("on:\n  push:\n    branches: [main]\n")


def test_the_commands_deny_warnings_and_skip_only_the_named_environmental_test():
    cmds = rust_local.commands()
    assert cmds[0][:3] == ["cargo", "fmt", "--check"]
    assert "-D" in cmds[1] and "warnings" in cmds[1]
    assert cmds[2][-2:] == ["--skip", "an_unresolvable_host_is_a_refusal_not_a_hang"]


def test_the_gate_runs_cargo_without_the_hooks_git_variables():
    env = {
        "PATH": "p",
        "GIT_DIR": "/r/.git",
        "GIT_INDEX_FILE": "i",
        "git_work_tree": "w",
        "HOME": "h",
    }
    assert rust_local.clean_env(env) == {"PATH": "p", "HOME": "h"}


def test_cargo_is_started_with_the_scrubbed_environment(monkeypatch):
    seen = []
    monkeypatch.setenv("GIT_DIR", "/somewhere/.git")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(rust_local, "changed_files", lambda: ["rust/ds-doors/src/close.rs"])
    monkeypatch.setattr(rust_local, "find_cargo", lambda: "cargo")
    monkeypatch.setattr(rust_local.kernel_dependencies, "check", lambda repo_root: [])

    def run(cmd, **kwargs):
        seen.append(kwargs["env"])
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(rust_local.subprocess, "run", run)
    assert rust_local.main() == 0
    assert len(seen) == 9 and all("GIT_DIR" not in env for env in seen)


def test_a_kernel_dependency_violation_fails_the_gate_after_cargo_passes(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(rust_local, "changed_files", lambda: ["rust/ds-store/Cargo.toml"])
    monkeypatch.setattr(rust_local, "find_cargo", lambda: "cargo")
    monkeypatch.setattr(
        rust_local.kernel_dependencies,
        "check",
        lambda repo_root: ["ds-store: depends on 'sha2', which is not on its allow-list"],
    )
    ok = type("R", (), {"returncode": 0, "stdout": ""})()
    monkeypatch.setattr(rust_local.subprocess, "run", lambda cmd, **kw: ok)
    assert rust_local.main() == 1
    assert "'sha2'" in capsys.readouterr().err


def test_a_machine_without_cargo_fails_the_gate_rather_than_passing_it(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(rust_local, "changed_files", lambda: ["rust/ds-doors/src/close.rs"])
    monkeypatch.setattr(rust_local, "find_cargo", lambda: None)
    assert rust_local.main() == 1


def test_a_failure_report_names_the_failing_test_even_when_it_scrolled_past():
    out = "\n".join(
        ["test a_b ... FAILED", "thread 't' panicked at x.rs:1:2:"]
        + [f"noise {i}" for i in range(500)]
    )
    report = rust_local.failure_report(out)
    assert "test a_b ... FAILED" in report and "panicked at x.rs" in report
    assert "noise 499" in report and "noise 100" not in report


def test_the_golden_commands_are_the_workflows_golden_step_run_in_check_mode():
    workflow = (rust_local.REPO_ROOT / rust_local.WORKFLOW).read_text(encoding="utf-8")
    step = workflow.split("name: Golden fixtures match the Python reference", 1)[1]
    in_ci = [
        line.strip().removeprefix("DS_GOLDEN=check cargo ").split()
        for line in step.splitlines()
        if line.strip().startswith("DS_GOLDEN=check cargo ")
    ]
    here = [cmd[1:] for cmd in rust_local.golden_commands()]
    assert here == in_ci


def test_the_gate_runs_the_golden_check_with_the_live_python_reference(monkeypatch):
    seen = []
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(rust_local, "changed_files", lambda: ["rust/ds-doors/src/close.rs"])
    monkeypatch.setattr(rust_local, "find_cargo", lambda: "cargo")
    monkeypatch.setattr(rust_local.kernel_dependencies, "check", lambda repo_root: [])

    def run(cmd, **kwargs):
        seen.append((cmd, kwargs["env"]))
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(rust_local.subprocess, "run", run)
    assert rust_local.main() == 0
    checked = [env for _cmd, env in seen if env.get("DS_GOLDEN") == "check"]
    assert len(checked) == len(rust_local.golden_commands()) == 4
    assert all(env["DS_PYTHON"] == rust_local.sys.executable for env in checked)
    assert not any("DS_GOLDEN" in env for _cmd, env in seen[:3])


def test_the_harness_files_are_the_workflows_python_harness_step():
    workflow = (rust_local.REPO_ROOT / rust_local.WORKFLOW).read_text(encoding="utf-8")
    step = workflow.split("name: Python harness against the ds-rs binary", 1)[1]
    line = next(ln for ln in step.splitlines() if "-m pytest -m install_check" in ln)
    in_ci = line.split("-m install_check", 1)[1].replace("-q", "").split()
    assert list(rust_local.HARNESS_FILES) == in_ci
    for name in rust_local.HARNESS_FILES:
        assert (rust_local.REPO_ROOT / name).is_file(), name


def test_the_gate_runs_the_python_harness_against_the_binary_it_just_built(monkeypatch):
    seen = []
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(rust_local, "changed_files", lambda: ["rust/ds-doors/src/close.rs"])
    monkeypatch.setattr(rust_local, "find_cargo", lambda: "cargo")
    monkeypatch.setattr(rust_local.kernel_dependencies, "check", lambda repo_root: [])

    def run(cmd, **kwargs):
        seen.append((cmd, kwargs["cwd"], kwargs["env"]))
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(rust_local.subprocess, "run", run)
    assert rust_local.main() == 0
    built = [i for i, (cmd, _cwd, _env) in enumerate(seen) if cmd[1:3] == ["build", "-p"]]
    harness = [i for i, (cmd, _cwd, _env) in enumerate(seen) if "install_check" in cmd]
    assert len(built) == len(harness) == 1 and built[0] < harness[0]
    cmd, cwd, env = seen[harness[0]]
    assert cwd == rust_local.REPO_ROOT
    assert env["DS_RS_BIN"] == str(rust_local.harness_binary())
    assert list(rust_local.HARNESS_FILES) == [a for a in cmd if a.startswith("tests/")]


def test_a_failing_harness_fails_the_gate(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(rust_local, "changed_files", lambda: ["rust/ds-doors/src/close.rs"])
    monkeypatch.setattr(rust_local, "find_cargo", lambda: "cargo")
    monkeypatch.setattr(rust_local.kernel_dependencies, "check", lambda repo_root: [])

    def run(cmd, **kwargs):
        code = 1 if "install_check" in cmd else 0
        return type("R", (), {"returncode": code, "stdout": "FAILED test_x"})()

    monkeypatch.setattr(rust_local.subprocess, "run", run)
    assert rust_local.main() == 1
    assert "FAILED" in capsys.readouterr().err
