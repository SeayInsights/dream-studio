"""A hook command is Dream Studio's only by its exact shape.

``studio_hook_cases.json`` is the list of commands and answers (some name a config root and the
files that exist, as a table, so no case reads the machine); ``rust/ds-install/tests/
studio_hook_cases.rs`` runs the same file through the Rust port, and
``test_studio_hook_targets_agree.py`` checks that it does.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.health import studio_hook_command
from core.health.studio_hook_command import is_studio_hook_command

_CASES = json.loads(Path(__file__).with_name("studio_hook_cases.json").read_text("utf-8"))


def _judge(case):
    files = case.get("files", {})
    return is_studio_hook_command(
        case["command"],
        windows=case["windows"],
        claude_dir=case.get("claude_dir"),
        head_of=files.get,
    )


@pytest.mark.parametrize("case", _CASES, ids=[f"{c['studio']}:{c['why']}" for c in _CASES])
def test_a_command_is_studios_exactly_when_the_cases_say_so(case):
    assert _judge(case) is case["studio"]


def test_the_cases_cover_both_answers_and_both_hosts():
    assert {c["studio"] for c in _CASES} == {True, False}
    assert {c["windows"] for c in _CASES} == {True, False}
    assert any("claude_dir" in c for c in _CASES) and any("files" in c for c in _CASES)
    assert len(_CASES) >= 100


@pytest.mark.parametrize(
    "command",
    [
        None,
        5,
        True,
        ["python", "-m", "runtime.dispatch.hooks"],
        {"python -m runtime.dispatch.hooks": 1},
    ],
)
def test_a_command_that_is_not_text_is_never_studios(command):
    assert is_studio_hook_command(command) is False


def test_the_other_emitter_module_is_not_matched():
    """``emitters.claude_code.other`` shares a package with a studio module and is not one."""
    for command in (
        "python -m emitters.claude_code.other",
        "C:\\app\\python.exe -I -X utf8 -m emitters.claude_code.other Stop",
    ):
        assert is_studio_hook_command(command, windows=False) is False
        assert is_studio_hook_command(command, windows=True) is False


def test_a_script_under_hooks_reads_the_real_file_system(tmp_path):
    """The default head reader is the file system: a file with the signature is Studio's, one
    without is the user's, one that is gone is judged by its name and place."""
    config = tmp_path / ".claude"
    (config / "hooks" / "dispatch").mkdir(parents=True)
    command = f"python {config}/hooks/run.py Stop"
    assert is_studio_hook_command(command, claude_dir=config) is True  # gone
    (config / "hooks" / "run.py").write_text("print('mine')\n", encoding="utf-8")
    assert is_studio_hook_command(command, claude_dir=config) is False  # the user's own
    (config / "hooks" / "run.py").write_text(
        '"""Spool emitter for Claude Code hooks."""\n', encoding="utf-8"
    )
    assert is_studio_hook_command(command, claude_dir=config) is True  # the old copy
    other = tmp_path / ".claude-work" / "hooks"
    other.mkdir(parents=True)
    foreign = f"python {other}/run.py Stop"
    assert is_studio_hook_command(foreign, claude_dir=config) is False  # gone, not ours
    (other / "run.py").write_text('"""Spool emitter for Claude Code hooks."""\n', encoding="utf-8")
    assert is_studio_hook_command(foreign, claude_dir=config) is True  # another root's copy


def test_the_table_is_spelled_in_the_case_the_comparison_folds_to():
    """A target with a capital letter could never match on a host that folds case."""
    table = studio_hook_command._TARGETS
    spelled = [*table["modules"], *table["scripts"], *table["hooks_dir_files"]]
    assert spelled and all(t == t.encode("ascii").decode().lower() for t in spelled)
    assert all(table[key] for key in ("modules", "scripts", "one_liner_paths", "one_liner"))
    assert table["retired_stub_marker"] and all(table["hooks_dir_files"].values())


def test_every_one_liner_path_builds_a_command_the_template_accepts():
    table = studio_hook_command._TARGETS
    for path in table["one_liner_paths"]:
        code = (
            table["one_liner"]
            .replace("{v}", "target")
            .replace("{path}", path)
            .replace("{args}", ",'Stop'")
        )
        assert studio_hook_command._is_studio_one_liner(code), path
