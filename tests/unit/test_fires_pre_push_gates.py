"""Fires-tests for the pre-push gates that no module of this repository owns.

Five gates in `canonical/policies/pre-push.yaml` are third-party tools or a thin script
around one, so no unit test of a gate module can show they refuse anything:

* format-check   black --check .
* lint-check     interfaces/cli/lint_baseline.py check   (flake8 against a pinned baseline)
* test-suite     pytest tests/evals
* pin-tests      pytest <the pin files>
* unit-collect   pytest tests/unit --collect-only

and `locale-decode` is a gate module whose own tests stop at the detection function, never
the exit code the push sees. Each test below plants one violation in a temporary tree and
runs the gate the way the push runs it: the manifest's own command, with `py` replaced by
the interpreter running this test, through `core.gates.pre_push.run_gate` with the temporary
tree as the repository root. A command edited in the manifest into something that cannot
fail (`black --version`, a file list with the failing pin removed) stops refusing the
planted violation, and the matching test fails.

Every violation has a control: the same tree without the violation passes, so the refusal is
the planted line and nothing else.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

from core.gates import locale_decode_gate
from core.gates.pre_push import DEFAULT_MANIFEST, run_gate
from interfaces.cli import lint_baseline


def _manifest_gate(gate_id: str) -> dict:
    gates = yaml.safe_load(DEFAULT_MANIFEST.read_text(encoding="utf-8"))["gates"]
    gate = next(g for g in gates if g["id"] == gate_id)
    command = [str(part) for part in gate["command"]]
    assert command[0] == "py", f"{gate_id} no longer starts with the launcher: {command}"
    return {**gate, "command": [sys.executable, *command[1:]]}


def _write(root: Path, relative: str, text: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _pytest_ini(root: Path) -> None:
    # A rootdir of its own, so the child pytest never discovers this repository's config.
    _write(root, "pytest.ini", "[pytest]\n")


def test_format_check_refuses_an_unformatted_file(tmp_path):
    gate = _manifest_gate("format-check")
    _write(tmp_path, "formatted.py", "x = 1\n")
    assert run_gate(gate, repo_root=tmp_path).passed

    _write(tmp_path, "unformatted.py", "x   =  1\n")
    result = run_gate(gate, repo_root=tmp_path)
    assert not result.passed
    assert "unformatted.py" in result.stderr_tail + result.stdout_tail


def test_lint_check_refuses_a_finding_the_baseline_does_not_hold(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(lint_baseline, "REPO_ROOT", tmp_path)
    baseline = tmp_path / "baseline.txt"
    _write(tmp_path, "tidy.py", "VALUE = 1\n")
    assert lint_baseline.main(["write-baseline", "--baseline", str(baseline)]) == 0
    capsys.readouterr()
    assert lint_baseline.main(["check", "--baseline", str(baseline)]) == 0
    capsys.readouterr()

    _write(tmp_path, "untidy.py", "import os\n")
    assert lint_baseline.main(["check", "--baseline", str(baseline)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "fail"
    assert any("F401" in line and "untidy.py" in line for line in report["new_findings"])


def test_test_suite_refuses_a_failing_eval(tmp_path):
    gate = _manifest_gate("test-suite")
    _pytest_ini(tmp_path)
    _write(tmp_path, "tests/evals/test_eval.py", "def test_eval():\n    assert True\n")
    assert run_gate(gate, repo_root=tmp_path).passed

    _write(tmp_path, "tests/evals/test_eval.py", "def test_eval():\n    assert 1 == 2\n")
    result = run_gate(gate, repo_root=tmp_path)
    assert not result.passed
    assert "test_eval" in result.stdout_tail


def _refuses_one_failing_file_of_its_list(gate_id: str, tmp_path: Path) -> None:
    gate = _manifest_gate(gate_id)
    files = [t for t in gate["command"] if t.startswith("tests/") and t.endswith(".py")]
    assert len(files) > 10, "the file list is the thing under test; it must not be empty"
    _pytest_ini(tmp_path)
    for name in files:
        _write(tmp_path, name, "def test_pin():\n    assert {'a'} == {'a'}\n")
    assert run_gate(gate, repo_root=tmp_path).passed

    drifted = files[len(files) // 2]
    _write(tmp_path, drifted, "def test_pin():\n    assert {'a'} == {'a', 'b'}\n")
    result = run_gate(gate, repo_root=tmp_path)
    assert not result.passed
    assert Path(drifted).name in result.stdout_tail


def test_pin_tests_refuses_a_drifted_pin(tmp_path):
    _refuses_one_failing_file_of_its_list("pin-tests", tmp_path)


def test_fires_tests_refuses_a_failing_fires_test(tmp_path):
    _refuses_one_failing_file_of_its_list("fires-tests", tmp_path)


def test_unit_collect_refuses_a_test_file_that_cannot_be_imported(tmp_path):
    gate = _manifest_gate("unit-collect")
    _pytest_ini(tmp_path)
    _write(tmp_path, "tests/unit/test_fine.py", "def test_fine():\n    pass\n")
    assert run_gate(gate, repo_root=tmp_path).passed

    _write(tmp_path, "tests/unit/test_broken.py", "import a_module_that_was_deleted\n")
    result = run_gate(gate, repo_root=tmp_path)
    assert not result.passed
    assert "test_broken" in result.stdout_tail


def test_locale_decode_exits_nonzero_for_a_call_that_decodes_with_the_locale(tmp_path, capsys):
    _write(
        tmp_path,
        "tool.py",
        "import subprocess\n\n\ndef run():\n"
        "    return subprocess.run(['git', 'log'], capture_output=True, text=True)\n",
    )
    assert locale_decode_gate.main([str(tmp_path)]) == 1
    assert "tool.py" in capsys.readouterr().out

    _write(
        tmp_path,
        "tool.py",
        "import subprocess\n\n\ndef run():\n"
        "    return subprocess.run(\n"
        "        ['git', 'log'], capture_output=True, text=True, encoding='utf-8'\n"
        "    )\n",
    )
    assert locale_decode_gate.main([str(tmp_path)]) == 0
