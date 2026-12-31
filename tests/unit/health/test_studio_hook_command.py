"""A hook command is Dream Studio's only by its exact shape.

``studio_hook_cases.json`` is the list of commands and answers; ``rust/ds-install/tests/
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


@pytest.mark.parametrize("case", _CASES, ids=[f"{c['studio']}:{c['why']}" for c in _CASES])
def test_a_command_is_studios_exactly_when_the_cases_say_so(case):
    assert is_studio_hook_command(case["command"], windows=case["windows"]) is case["studio"]


def test_the_cases_cover_both_answers_and_both_hosts():
    assert {c["studio"] for c in _CASES} == {True, False}
    assert {c["windows"] for c in _CASES} == {True, False}
    assert len(_CASES) >= 50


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


def test_the_table_is_spelled_in_the_case_the_comparison_folds_to():
    """A target with a capital letter could never match on a host that folds case."""
    table = studio_hook_command._TARGETS
    spelled = [*table["modules"], *table["scripts"]]
    assert spelled and all(t == t.encode("ascii").decode().lower() for t in spelled)
    assert all(table[key] for key in ("modules", "scripts", "one_liner_paths"))
    assert table["one_liner_call"]
