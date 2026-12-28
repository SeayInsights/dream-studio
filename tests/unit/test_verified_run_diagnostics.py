"""Language diagnostics of a change, base against final, and the gates built on them (work order 78881aa0, tasks
ff955c41 and 4aed132c).

The language tools are replaced by stand-ins that read the files of the tree they are given, so these test what the
harness does with a tool's answer: which errors are new, when a tool is skipped, and what the gates say. The real tools
are in ``tests/install_checks/test_diagnostics_tools.py``.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from core.verified_runs import diagnostics
from core.verified_runs.diagnostics import (
    Diagnostic,
    DiagnosticsReport,
    ToolRun,
    check_diagnostics,
    new_errors,
    parse_cargo,
    parse_pyright,
    parse_tsc,
    run_tool,
    runs_workspace_code,
)
from core.verified_runs.verdict import (
    FAIL,
    PASS,
    UNVERIFIED,
    decide,
    gate_diagnostics,
    gate_reference_integrity,
)


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def _git(cwd: Path, *args: str) -> str:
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


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


# ---- reading each tool's output ---------------------------------------------------------------------------------


def test_pyright_json_errors_are_read_warnings_are_not_and_paths_are_relative(tmp_path):
    out = json.dumps(
        {
            "generalDiagnostics": [
                {
                    "file": str(tmp_path / "pkg" / "a.py"),
                    "severity": "error",
                    "message": 'Import "nosuchmod" could not be resolved',
                    "range": {"start": {"line": 4, "character": 7}},
                    "rule": "reportMissingImports",
                },
                {
                    "file": str(tmp_path / "a.py"),
                    "severity": "warning",
                    "message": "unused",
                    "range": {"start": {"line": 0}},
                    "rule": "reportUnusedImport",
                },
                {
                    "file": str(tmp_path / "a.py"),
                    "severity": "error",
                    "message": 'Type "int"\n  is not str',
                    "range": {"start": {"line": 1}},
                    "rule": "reportAssignmentType",
                },
            ]
        }
    )
    found = parse_pyright(tmp_path, "some banner\n" + out + "\n")
    assert [(d.path, d.line, d.code) for d in found] == [
        ("pkg/a.py", 5, "reportMissingImports"),
        ("a.py", 2, "reportAssignmentType"),
    ]
    assert found[0].is_reference and not found[1].is_reference
    assert "\n" not in found[1].message
    assert parse_pyright(tmp_path, "not json at all") is None


def test_tsc_error_lines_are_read():
    text = (
        "a.ts(1,17): error TS2307: Cannot find module './nope' or its corresponding type declarations.\n"
        "src/b.ts(2,5): error TS2322: Type 'string' is not assignable to type 'number'.\n"
        "src/b.ts(3,13): error TS2304: Cannot find name 'zzz'.\n"
        "Found 3 errors.\n"
    )
    found = parse_tsc(Path("."), text)
    assert [(d.path, d.line, d.code, d.is_reference) for d in found] == [
        ("a.ts", 1, "TS2307", True),
        ("src/b.ts", 2, "TS2322", False),
        ("src/b.ts", 3, "TS2304", True),
    ]


def test_cargo_json_errors_are_read_and_the_closing_summary_and_warnings_are_not():
    def message(level, code, text, spans):
        return json.dumps(
            {
                "reason": "compiler-message",
                "message": {
                    "level": level,
                    "code": {"code": code} if code else None,
                    "message": text,
                    "spans": spans,
                },
            }
        )

    span = [{"file_name": "src/lib.rs", "line_start": 3, "is_primary": True}]
    text = "\n".join(
        [
            message("error", "E0432", "unresolved import `nope`", span),
            message("error", "E0308", "mismatched types", span),
            message("warning", None, "unused variable", span),
            message("error", None, "aborting due to 2 previous errors", []),
            json.dumps({"reason": "compiler-artifact"}),
            "error: could not compile `x` (lib) due to 2 previous errors",
        ]
    )
    found = parse_cargo(Path("."), text)
    assert [(d.path, d.line, d.code, d.is_reference) for d in found] == [
        ("src/lib.rs", 3, "E0432", True),
        ("src/lib.rs", 3, "E0308", False),
    ]


# ---- what is new ------------------------------------------------------------------------------------------------


def _d(code="TS2307", message="Cannot find module './x'", path="a.ts", line=1, tool="tsc"):
    return Diagnostic(tool, path, line, code, message)


def test_an_error_the_base_already_had_is_not_new_even_when_its_line_moved():
    base = ToolRun("tsc", "ok", "", (_d(line=1),))
    final = ToolRun("tsc", "ok", "", (_d(line=40), _d(message="Cannot find module './y'", line=2)))
    assert [d.message for d in new_errors(base, final)] == ["Cannot find module './y'"]


def test_a_second_copy_of_a_known_error_is_new():
    base = ToolRun("tsc", "ok", "", (_d(),))
    final = ToolRun("tsc", "ok", "", (_d(line=1), _d(line=9)))
    assert [d.line for d in new_errors(base, final)] == [9]


# ---- running both trees -----------------------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path):
    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q", "-b", "main")
    (target / "tsconfig.json").write_text("{}", encoding="utf-8")
    (target / "mod.py").write_text("import os\nprint(os.name)\n", encoding="utf-8")
    base = _commit(target, "base")
    return target, base


def _fake_tool(monkeypatch, *, binaries=("pyright",), status=None):
    """A ``pyright`` that reports an unresolved import for every ``import nosuch`` line of the files it is given."""
    monkeypatch.setattr(
        diagnostics.shutil, "which", lambda name: f"/bin/{name}" if name in binaries else None
    )
    seen = []

    def fake(tool, tree, files, timeout_s=0):
        seen.append((tool.name, tree.name, tuple(files)))
        if status and status.get(tree.name):
            return ToolRun(tool.name, status[tree.name], "told so")
        found = []
        for name in files:
            for number, line in enumerate(
                (tree / name).read_text(encoding="utf-8").splitlines(), 1
            ):
                if line.startswith("import nosuch"):
                    found.append(
                        Diagnostic(
                            tool.name,
                            name,
                            number,
                            "reportMissingImports",
                            f'Import "{line[7:]}" could not be resolved',
                        )
                    )
        return ToolRun(tool.name, "ok", "", tuple(found))

    monkeypatch.setattr(diagnostics, "run_tool", fake)
    return seen


def test_an_import_the_change_introduced_is_a_new_reference_error(repo, monkeypatch):
    target, base = repo
    seen = _fake_tool(monkeypatch)
    (target / "mod.py").write_text(
        "import os\nimport nosuchmod\nprint(os.name)\n", encoding="utf-8"
    )
    final = _commit(target, "break")
    report = check_diagnostics(target, base, final, ["mod.py"])
    assert report.ran == ["pyright"] and report.problems == [] and report.skipped == []
    assert [(d.path, d.line, d.is_reference) for d in report.new] == [("mod.py", 2, True)]
    assert [d.code for d in report.new_references] == ["reportMissingImports"]
    # Both trees were checked, each as a clone at its own commit, and only the changed file was handed to the tool.
    assert sorted((side, files) for _t, side, files in seen) == [
        ("base", ("mod.py",)),
        ("final", ("mod.py",)),
    ]


def test_a_broken_import_the_base_already_had_is_not_the_runs(repo, monkeypatch):
    target, _ = repo
    _fake_tool(monkeypatch)
    (target / "mod.py").write_text("import nosuchmod\nprint(1)\n", encoding="utf-8")
    base = _commit(target, "already broken")
    (target / "mod.py").write_text("print(2)\nimport nosuchmod\n", encoding="utf-8")
    final = _commit(target, "moved it")
    report = check_diagnostics(target, base, final, ["mod.py"])
    assert report.ran == ["pyright"] and report.new == []


def test_a_tool_that_is_not_installed_is_not_run_and_says_nothing(repo, monkeypatch):
    target, base = repo
    seen = _fake_tool(monkeypatch, binaries=())
    (target / "mod.py").write_text("import nosuchmod\n", encoding="utf-8")
    final = _commit(target, "break")
    report = check_diagnostics(target, base, final, ["mod.py"])
    assert report.empty and seen == [] and report.new == []
    assert gate_reference_integrity(report) is None and gate_diagnostics(report) is None


def test_a_file_in_a_language_no_tool_covers_runs_nothing(repo, monkeypatch):
    target, base = repo
    seen = _fake_tool(monkeypatch, binaries=("pyright", "tsc", "cargo"))
    (target / "notes.md").write_text("x\n", encoding="utf-8")
    final = _commit(target, "docs")
    assert check_diagnostics(target, base, final, ["notes.md"]).empty and seen == []


def test_typescript_without_a_tsconfig_is_skipped_by_name(tmp_path, monkeypatch):
    target = tmp_path / "t"
    target.mkdir()
    _git(target, "init", "-q", "-b", "main")
    (target / "a.ts").write_text("export {};\n", encoding="utf-8")
    base = _commit(target, "base")
    (target / "a.ts").write_text("export const x = 1;\n", encoding="utf-8")
    final = _commit(target, "edit")
    seen = _fake_tool(monkeypatch, binaries=("tsc",))
    report = check_diagnostics(target, base, final, ["a.ts"])
    assert report.skipped == ["tsc: no tsconfig.json"] and seen == [] and report.empty


@pytest.mark.parametrize(
    ("status", "expect"),
    [
        ({"final": "timeout", "base": "ok"}, "did not finish"),
        ({"final": "unusable", "base": "ok"}, "could not check the final tree"),
        ({"final": "ok", "base": "unusable"}, "could not check the base tree"),
    ],
)
def test_a_tool_that_cannot_answer_for_this_change_is_a_problem_not_a_pass(
    repo, monkeypatch, status, expect
):
    target, base = repo
    _fake_tool(monkeypatch, status=status)
    (target / "mod.py").write_text("print(3)\n", encoding="utf-8")
    final = _commit(target, "edit")
    report = check_diagnostics(target, base, final, ["mod.py"])
    assert report.ran == [] and report.new == [] and len(report.problems) == 1
    assert expect in report.problems[0]
    assert gate_diagnostics(report).state == "unverified" and gate_diagnostics(report).waivable
    assert (
        gate_reference_integrity(report) is None
    )  # nothing finished, so nothing is claimed about references


def test_a_tool_unusable_on_both_trees_is_skipped_as_if_absent(repo, monkeypatch):
    target, base = repo
    _fake_tool(monkeypatch, status={"final": "unusable", "base": "unusable"})
    (target / "mod.py").write_text("print(3)\n", encoding="utf-8")
    final = _commit(target, "edit")
    report = check_diagnostics(target, base, final, ["mod.py"])
    assert report.empty and report.skipped == ["pyright: told so"]


def test_a_run_that_only_deleted_python_files_checks_nothing(repo, monkeypatch):
    target, base = repo
    seen = _fake_tool(monkeypatch)
    (target / "mod.py").unlink()
    final = _commit(target, "delete")
    assert check_diagnostics(target, base, final, ["mod.py"]).empty and seen == []


def test_the_temporary_trees_are_removed(repo, monkeypatch, tmp_path):
    target, base = repo
    _fake_tool(monkeypatch)
    made = []
    real = diagnostics.tempfile.mkdtemp
    monkeypatch.setattr(
        diagnostics.tempfile, "mkdtemp", lambda **kw: made.append(real(**kw)) or made[-1]
    )
    (target / "mod.py").write_text("print(4)\n", encoding="utf-8")
    final = _commit(target, "edit")
    check_diagnostics(target, base, final, ["mod.py"])
    assert made and not any(Path(p).exists() for p in made)


# ---- the gates --------------------------------------------------------------------------------------------------


def test_a_new_unresolved_import_fails_the_reference_gate_and_the_verdict():
    report = DiagnosticsReport(
        ran=["pyright"], new=[_d("reportMissingImports", "x", "a.py", 3, "pyright")]
    )
    gate = gate_reference_integrity(report)
    assert (
        gate.state == "fail" and "a.py:3 reportMissingImports" in gate.detail and not gate.waivable
    )
    assert gate_diagnostics(report).state == "pass"
    assert decide([gate], "tree").outcome == FAIL


def test_a_new_type_error_fails_the_diagnostics_gate_not_the_reference_gate():
    report = DiagnosticsReport(ran=["tsc"], new=[_d("TS2322", "Type 'string' is not assignable")])
    assert gate_reference_integrity(report).state == "pass"
    assert gate_diagnostics(report).state == "fail"


def test_no_new_error_passes_both_gates():
    report = DiagnosticsReport(ran=["tsc", "cargo"])
    assert [g.state for g in (gate_reference_integrity(report), gate_diagnostics(report))] == [
        "pass",
        "pass",
    ]
    assert decide([gate_reference_integrity(report), gate_diagnostics(report)], "t").outcome == PASS


def test_a_waivable_unverified_diagnostics_gate_leaves_the_run_unverified():
    report = DiagnosticsReport(ran=["cargo"], problems=["pyright did not finish: killed"])
    assert decide([gate_diagnostics(report)], "t").outcome == UNVERIFIED


# ---- running a tool for real (no language tool needed: a stand-in program) ---------------------------------------


def test_run_tool_reads_what_the_program_prints_and_never_raises(tmp_path, monkeypatch):
    tool = diagnostics.TOOLS[1]  # tsc
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: None)
    assert run_tool(tool, tmp_path, []).status == "unusable"

    class Ran:
        def __init__(self, code, out, timed_out=False):
            self.exit_code, self.output_tail, self.timed_out = code, out, timed_out

    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "/bin/tsc")
    answers = iter(
        [
            Ran(2, "a.ts(1,1): error TS2304: Cannot find name 'q'.\n"),
            Ran(2, "error TS5083: Cannot read file tsconfig.json\n"),
            Ran(0, ""),
            Ran(None, "", timed_out=True),
        ]
    )
    monkeypatch.setattr(diagnostics, "run_bounded", lambda *a, **k: next(answers))
    first = run_tool(tool, tmp_path, [])
    assert first.status == "ok" and [d.code for d in first.diagnostics] == ["TS2304"]
    broken = run_tool(tool, tmp_path, [])
    assert broken.status == "unusable" and "TS5083" in broken.detail
    assert run_tool(tool, tmp_path, []).status == "ok"
    assert run_tool(tool, tmp_path, []).status == "timeout"


def test_cargo_is_not_run_on_a_tree_that_would_run_the_providers_code(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "/bin/cargo")
    monkeypatch.setattr(
        diagnostics, "run_bounded", lambda *a, **k: pytest.fail("cargo was run on host code")
    )
    cargo = diagnostics.TOOLS[2]
    cases = {
        "build script file": {"Cargo.toml": '[package]\nname="a"\n', "build.rs": "fn main(){}\n"},
        "build key": {"Cargo.toml": '[package]\nname="a"\nbuild = "gen.rs"\n'},
        "proc macro": {"m/Cargo.toml": "[lib]\nproc-macro = true\n"},
        "wrapper config": {
            "Cargo.toml": '[package]\nname="a"\n',
            ".cargo/config.toml": "[build]\nrustc-wrapper='x'\n",
        },
    }
    for label, files in cases.items():
        tree = tmp_path / label.replace(" ", "_")
        for name, text in files.items():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text(text, encoding="utf-8")
        assert runs_workspace_code(tree), label
        result = run_tool(cargo, tree, [])
        assert result.status == "unusable" and result.detail.startswith("not run:"), label
    clean = tmp_path / "clean"
    (clean / "src").mkdir(parents=True)
    (clean / "Cargo.toml").write_text('[package]\nname="a"\n', encoding="utf-8")
    assert runs_workspace_code(clean) is None


# ---- a run that introduces a broken import is stopped before the slow checks ----------------------------------------

from core.verified_runs import session  # noqa: E402
from core.verified_runs.duplicates import Registry  # noqa: E402
from core.verified_runs.session import TaskSpec, run_verified_task  # noqa: E402
from core.verified_runs.task_loop import TaskBudget  # noqa: E402
from tests.unit.test_verified_run_end_to_end import (  # noqa: E402
    ADD_CHECK,
    ADD_GOOD,
    TEST_ADD,
    Scripted,
    make_target,
)

BROKEN = "import nosuchmod\n" + ADD_GOOD


def _run_session(tmp_path, monkeypatch, **spec):
    _fake_tool(monkeypatch)
    target = make_target(tmp_path, {"README.md": "x\n"})
    adapter = Scripted(
        [
            {"app.py": BROKEN, "test_app.py": TEST_ADD},
            {"app.py": ADD_GOOD, "test_app.py": TEST_ADD},
        ]
    )
    result = run_verified_task(
        target,
        tmp_path / "home",
        TaskSpec(
            "write add(a, b)",
            checks=[ADD_CHECK],
            require_contracts=False,
            budget=TaskBudget(max_attempts=3),
            **spec,
        ),
        adapter,
        registry=Registry(tmp_path / "registry.db"),
        run_id="demo-diag",
    )
    return result, adapter


def test_a_run_that_introduces_a_broken_import_fails_at_once_and_is_told_what_to_fix(
    tmp_path, monkeypatch
):
    paid_for = []
    for name in ("check_duplicates", "_effectiveness", "check_contracts"):
        real = getattr(session, name)
        monkeypatch.setattr(
            session,
            name,
            lambda *a, _real=real, _name=name, **k: paid_for.append(_name) or _real(*a, **k),
        )
    result, adapter = _run_session(tmp_path, monkeypatch)
    first, second = result.task.attempts
    assert first.verdict.outcome == FAIL
    gates = {g.name: g for g in first.verdict.gates}
    assert gates["reference_integrity"].state == "fail"
    assert "app.py:1 reportMissingImports" in gates["reference_integrity"].detail
    # Fail fast: the slower gates were not computed for the doomed attempt, and the provider is told the import.
    assert "duplicates" not in gates and "checks" not in gates
    assert "nosuchmod" in adapter.prompts[1]
    # The second attempt (which fixed it) went through every gate, the reference gate among them.
    assert second.verdict.outcome == PASS
    assert {g.name: g.state for g in second.verdict.gates}["reference_integrity"] == "pass"
    assert paid_for.count("check_duplicates") == 1  # only the second attempt paid for it


def test_the_diagnostics_can_be_switched_off_for_a_run(tmp_path, monkeypatch):
    monkeypatch.setattr(
        session,
        "check_diagnostics",
        lambda *a, **k: pytest.fail("diagnostics ran when switched off"),
    )
    result, _adapter = _run_session(tmp_path, monkeypatch, diagnostics=False)
    assert result.task.attempts[0].verdict.outcome != FAIL or all(
        g.name != "reference_integrity" for g in result.task.attempts[0].verdict.gates
    )


def test_a_new_error_earns_another_attempt_but_a_tool_that_did_not_finish_does_not():
    from core.verified_runs.task_loop import _retriable
    from core.verified_runs.verdict import Verdict

    errors = DiagnosticsReport(ran=["tsc"], new=[_d()])
    stuck = DiagnosticsReport(ran=[], problems=["tsc did not finish: killed"])
    assert _retriable(Verdict(FAIL, "t", [gate_reference_integrity(errors)]))
    assert _retriable(
        Verdict(FAIL, "t", [gate_diagnostics(DiagnosticsReport(ran=["tsc"], new=[_d("TS2322")]))])
    )
    assert not _retriable(Verdict(UNVERIFIED, "t", [gate_diagnostics(stuck)]))
