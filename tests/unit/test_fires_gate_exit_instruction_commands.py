"""instruction_commands (gate instruction-commands): a dangling command makes main() return 1.

The gate's own tests drive ``unresolved_commands()``. What the push and CI read is the return
code of ``main()``, so this plants a command that cannot run in a temporary ``canonical`` tree,
points the gate at that tree and asserts the exit status. A ``main()`` that returned 0 on
findings would pass every inner-function test and fail this one.
"""

from __future__ import annotations

from pathlib import Path

from core.gates import instruction_commands


def _skill(root: Path, body: str) -> None:
    target = root / "canonical" / "skills" / "planted" / "SKILL.md"
    target.parent.mkdir(parents=True)
    target.write_text(body, encoding="utf-8")


def test_a_skill_telling_the_agent_to_run_a_script_that_does_not_exist_makes_main_return_1(
    tmp_path, monkeypatch, capsys
):
    _skill(tmp_path, "# Planted\n\nBefore delivery run py scripts/never_committed_linter.py now.\n")
    monkeypatch.setattr(instruction_commands, "REPO_ROOT", tmp_path)

    assert instruction_commands.main() == 1

    out = capsys.readouterr().out
    assert "scripts/never_committed_linter.py" in out
    assert "FAIL" in out


def test_a_skill_telling_the_agent_to_run_a_module_that_does_not_exist_makes_main_return_1(
    tmp_path, monkeypatch, capsys
):
    _skill(tmp_path, "# Planted\n\nRun `py -m core.gates.module_nobody_ever_wrote` first.\n")
    monkeypatch.setattr(instruction_commands, "REPO_ROOT", tmp_path)

    assert instruction_commands.main() == 1

    assert "core.gates.module_nobody_ever_wrote" in capsys.readouterr().out
