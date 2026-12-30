"""python_inventory (gate python-inventory): an unclassified Python file makes main() return 1.

The inventory's tests call ``problems_in()`` and ``problems()`` and read the list. What the push
reads is ``main()``'s return code. This builds a temporary git repository holding a Python file
no rule places, points the gate's default repository at it (the same default ``main()`` uses
when run as ``py -m core.gates.python_inventory``) and asserts the exit status and that the
planted file is named.
"""

from __future__ import annotations

import os
import subprocess
import sys

from core.gates import python_inventory as pi


def test_a_tracked_python_file_no_rule_classifies_makes_main_return_1(
    tmp_path, monkeypatch, capsys
):
    for name in [k for k in os.environ if k.upper().startswith("GIT_")]:
        monkeypatch.delenv(name)
    repo = tmp_path / "repo"
    (repo / "canonical" / "python-removal").mkdir(parents=True)
    (repo / "canonical" / "python-removal" / "inventory.json").write_text("{}\n", encoding="utf-8")
    (repo / "planted_toplevel_tool.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    monkeypatch.setattr(pi.problems, "__defaults__", (repo,))
    monkeypatch.setattr(sys, "path", list(sys.path))  # main() prepends the repository root

    assert pi.main([]) == 1

    assert "planted_toplevel_tool.py: no rule classifies" in capsys.readouterr().err
