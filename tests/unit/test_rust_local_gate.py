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
    assert "rust/**" in patterns and ".github/workflows/rust.yml" in patterns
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
