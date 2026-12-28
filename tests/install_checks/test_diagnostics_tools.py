"""The real ``pyright``, ``tsc`` and ``cargo`` as the diagnostics runner calls them (work order 78881aa0).

Machine-specific: each needs its tool on PATH. Marked install_check, so it is never collected by default and FAILS (never
skips) when a tool is absent.

    py -m pytest -m install_check tests/install_checks/test_diagnostics_tools.py
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from core.verified_runs.diagnostics import check_diagnostics

pytestmark = pytest.mark.install_check

ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=ENV,
    )
    return done.stdout.strip()


def _before_and_after(tmp_path: Path, files: dict[str, str], broken: dict[str, str]):
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    for name, text in broken.items():
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    return repo, base, _git(repo, "rev-parse", "HEAD")


def _only_new(report, tool: str):
    assert report.problems == [] and report.skipped == [], report
    assert report.ran == [tool]
    return {(d.path, d.code) for d in report.new}


def test_pyright_finds_a_new_unresolved_import_and_name_and_ignores_an_old_one(tmp_path):
    base = "import oldmissing\nimport os\nprint(os.name)\n"
    changed = "import oldmissing\nimport os\nimport newmissing\nfrom os import nosuchname\nprint(os.name, nope)\n"
    repo, b, f = _before_and_after(tmp_path, {"m.py": base}, {"m.py": changed})
    found = _only_new(check_diagnostics(repo, b, f, ["m.py"]), "pyright")
    assert found == {
        ("m.py", "reportMissingImports"),
        ("m.py", "reportAttributeAccessIssue"),
        ("m.py", "reportUndefinedVariable"),
    }


def test_tsc_finds_a_new_unresolved_module_and_name_and_a_type_error(tmp_path):
    cfg = '{"compilerOptions": {"strict": true, "noEmit": true}}'
    base = "export const a: number = 1;\n"
    changed = base + "import {x} from './nope';\nconsole.log(zzz);\nexport const b: number = 's';\n"
    repo, b, f = _before_and_after(
        tmp_path, {"tsconfig.json": cfg, "a.ts": base}, {"a.ts": changed}
    )
    found = _only_new(check_diagnostics(repo, b, f, ["a.ts"]), "tsc")
    assert found == {("a.ts", "TS2307"), ("a.ts", "TS2304"), ("a.ts", "TS2322")}


def test_cargo_check_finds_a_new_unresolved_import_and_refuses_a_build_script(tmp_path):
    manifest = '[package]\nname = "x"\nversion = "0.1.0"\nedition = "2021"\n'
    base = "pub fn a() -> u32 { 1 }\n"
    changed = base + 'use nosuchcrate::thing;\npub fn b() -> u32 { let x: u32 = "s"; x }\n'
    repo, b, f = _before_and_after(
        tmp_path, {"Cargo.toml": manifest, "src/lib.rs": base}, {"src/lib.rs": changed}
    )
    found = _only_new(check_diagnostics(repo, b, f, ["src/lib.rs"]), "cargo")
    assert ("src/lib.rs", "E0432") in found and ("src/lib.rs", "E0308") in found
    # A build script is the provider's program: cargo is not run on that tree, and the run is left unverified.
    repo2, b2, f2 = _before_and_after(
        tmp_path / "b",
        {"Cargo.toml": manifest, "src/lib.rs": base},
        {"build.rs": "fn main() {}\n", "src/lib.rs": changed},
    )
    report = check_diagnostics(repo2, b2, f2, ["src/lib.rs"])
    assert report.new == [] and report.ran == [] and "build.rs" in report.problems[0]
