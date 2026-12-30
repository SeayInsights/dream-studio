"""Guards that a Studio-managed run does not depend on any hook.

Admission, the verdict, retries and promotion depend only on Studio's own mediation, the evidence record and the
checks it ran. These tests scan every core/verified_runs module for an import or mention of a hook, and import the
whole package with the hook locations blocked.
"""

from __future__ import annotations

import ast
import os
import pkgutil
import re
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "core" / "verified_runs"


def admission_modules() -> list[Path]:
    return sorted(PACKAGE.rglob("*.py"))


HOOK_NAME = re.compile(
    r"on-[a-z\-]+\.py|hooks\.json|hooks_template|runtime[./]hooks|settings_merge"
)
HOOK_PACKAGES = ("runtime", "emitters", "hooks", "integrations")


def hook_references(source: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] in HOOK_PACKAGES]
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in HOOK_PACKAGES:
                found.append(node.module)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found += HOOK_NAME.findall(node.value)
    return found


def test_no_admission_module_imports_or_names_a_hook():
    modules = admission_modules()
    assert len(modules) >= 15, "the scan found too few modules to mean anything"
    for path in modules:
        refs = hook_references(path.read_text(encoding="utf-8"))
        assert refs == [], f"{path.relative_to(ROOT)} depends on a hook: {refs}"


def test_the_hook_reference_scan_sees_an_import_a_path_and_a_script_name():
    assert hook_references("from runtime.hooks.meta import x\n")
    assert hook_references("import emitters.claude_code.project\n")
    assert hook_references("p = 'runtime/hooks/meta/on-edit-enforce.py'\n")
    assert hook_references("name = 'hooks.json'\n")
    assert not hook_references("import json\nx = 'a hook is a thing'\n")


def test_the_whole_package_imports_with_every_hook_location_unavailable():
    code = textwrap.dedent("""
        import importlib, pkgutil, sys
        from importlib.abc import MetaPathFinder

        class Block(MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name.split('.')[0] in ('emitters', 'hooks') or name.startswith('runtime'):
                    raise ImportError('blocked hook location: ' + name)

        sys.meta_path.insert(0, Block())
        import core.verified_runs as pkg
        names = [m.name for m in pkgutil.walk_packages(pkg.__path__, 'core.verified_runs.')]
        for name in names:
            importlib.import_module(name)
        touched = [m for m in sys.modules if m.split('.')[0] in ('emitters', 'hooks') or m.startswith('runtime')]
        print(len(names), touched)
        """)
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={"SYSTEMROOT": os.environ.get("SYSTEMROOT", "")},
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    count, touched = done.stdout.strip().split(" ", 1)
    assert int(count) >= 15 and touched == "[]", done.stdout


def test_the_module_inventory_matches_the_files_so_the_import_check_covers_them_all():
    walked = {m.name for m in pkgutil.walk_packages([str(PACKAGE)], "core.verified_runs.")}
    files = {
        "core.verified_runs." + ".".join(p.relative_to(PACKAGE).with_suffix("").parts)
        for p in PACKAGE.rglob("*.py")
        if p.name != "__init__.py"
    }
    assert files <= walked
