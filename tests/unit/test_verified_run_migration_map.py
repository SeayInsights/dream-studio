"""Guards for the hook and marketplace migration map.

The map says what replaces each Claude hook for a Studio-managed run and which parts of the plugin
install path may move. These tests make that statement checkable: every hook script and plugin component
in the tree is mapped, every replacement and proof the map cites exists, a hook that can deny is
classified as enforcement, an enforcement hook is not dropped from the shipped hook configuration before
its replacement covers its whole duty, and no admission module reads a hook.
"""

from __future__ import annotations

import ast
import dataclasses
import importlib
import json
import os
import pkgutil
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from core.verified_runs import migration_map as mm

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "core" / "verified_runs"
HOOK_CONFIGS = (
    ROOT / "integrations" / "targets" / "claude_code" / "hooks_template.json",
    ROOT / "hooks" / "hooks.json",
)
#: Hook entry points that are not on-*.py files, by the name the configurations call them.
ENTRY_POINTS = {
    "enqueue.py": "runtime/hooks/enqueue.py",
    "run.py": "emitters/claude_code/run.py",
    "hooks.py": "runtime/dispatch/hooks.py",
    "on-commit.py": "hooks/on-commit.py",
}
DENY_MARKERS = ("permissionDecision", '"decision": "block"', "'decision': 'block'")


def hook_scripts_on_disk() -> set[str]:
    found = {
        p.relative_to(ROOT).as_posix()
        for p in (ROOT / "runtime" / "hooks").rglob("*.py")
        if p.name.startswith("on-") or p.name == "enqueue.py"
    }
    found |= set(ENTRY_POINTS.values()) | {"hooks/git/pre-push"}
    return found


def scripts_named_by(config: Path) -> set[str]:
    return set(re.findall(r"[\w.\-]+\.py", config.read_text(encoding="utf-8")))


def unmapped_hooks(hooks: dict[str, mm.HookEntry], on_disk: set[str], named: set[str]) -> list[str]:
    """What the map does not cover, and what it names that is not there."""
    problems = [f"hook script not mapped: {p}" for p in sorted(on_disk - set(hooks))]
    problems += [f"mapped but not in the tree: {p}" for p in sorted(set(hooks) - on_disk)]
    by_name = {Path(p).name for p in hooks} | set(ENTRY_POINTS)
    problems += [
        f"named by a hook configuration but not mapped: {n}" for n in sorted(named - by_name)
    ]
    return problems


def test_every_hook_script_and_every_script_a_configuration_names_is_mapped():
    named: set[str] = set()
    for config in HOOK_CONFIGS:
        named |= scripts_named_by(config)
    assert named, "the hook configurations name no script; the guard would pass on nothing"
    assert unmapped_hooks(mm.HOOKS, hook_scripts_on_disk(), named) == []


def test_the_coverage_check_reports_an_unmapped_script_and_a_stale_entry():
    trimmed = {k: v for k, v in mm.HOOKS.items() if not k.endswith("on-token-log.py")}
    assert any(
        "on-token-log.py" in p for p in unmapped_hooks(trimmed, hook_scripts_on_disk(), set())
    )
    stale = dict(
        mm.HOOKS, **{"runtime/hooks/meta/on-gone.py": mm.HOOKS["runtime/hooks/enqueue.py"]}
    )
    assert any("on-gone.py" in p for p in unmapped_hooks(stale, hook_scripts_on_disk(), set()))
    assert any(
        "on-new.py" in p for p in unmapped_hooks(mm.HOOKS, hook_scripts_on_disk(), {"on-new.py"})
    )


def has_deny_marker(path: Path) -> bool:
    text = path.read_text(encoding="utf-8")
    return any(marker in text for marker in DENY_MARKERS)


def test_a_hook_that_can_deny_is_classified_as_enforcement_and_nothing_else_is():
    for rel, entry in mm.HOOKS.items():
        path = ROOT / rel
        if not path.suffix == ".py":
            continue
        assert has_deny_marker(path) == (entry.role == "enforcement"), rel


def test_the_deny_marker_check_sees_a_hook_that_gained_a_deny(tmp_path):
    quiet = tmp_path / "on-x.py"
    quiet.write_text("print('observed')\n", encoding="utf-8")
    loud = tmp_path / "on-y.py"
    loud.write_text('print(json.dumps({"permissionDecision": "deny"}))\n', encoding="utf-8")
    assert not has_deny_marker(quiet)
    assert has_deny_marker(loud)


def resolve_symbol(ref: str):
    module, _, symbol = ref.partition(":")
    return getattr(importlib.import_module(module), symbol)


def node_exists(node: str) -> bool:
    path, _, name = node.partition("::")
    file = ROOT / path
    if not file.is_file():
        return False
    tree = ast.parse(file.read_text(encoding="utf-8"))
    return any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
        for n in ast.walk(tree)
    )


def test_every_enforcement_hook_cites_a_replacement_that_imports_and_proof_that_exists():
    hooks = mm.enforcement_hooks()
    assert hooks, "no enforcement hook is mapped; the guard would pass on nothing"
    for rel in hooks:
        entry = mm.HOOKS[rel]
        assert entry.replacement and callable(resolve_symbol(entry.replacement)), rel
        assert entry.proof, rel
        for node in entry.proof:
            assert node_exists(node), f"{rel} cites a test that does not exist: {node}"


def test_the_proof_check_fails_for_a_test_that_is_not_there():
    assert node_exists(
        "tests/unit/test_verified_run_migration_map.py::test_the_proof_check_fails_for_a_test_that_is_not_there"
    )
    assert not node_exists("tests/unit/test_verified_run_migration_map.py::test_nothing")
    assert not node_exists("tests/unit/test_no_such_file.py::test_x")


def test_only_enforcement_hooks_carry_a_replacement():
    for rel, entry in mm.HOOKS.items():
        if entry.role != "enforcement":
            assert (
                entry.replacement is None and not entry.proof and not entry.covers_whole_duty
            ), rel


def test_no_enforcement_hook_is_removable_while_its_replacement_leaves_part_of_its_duty_open():
    assert [p for p in mm.HOOKS if mm.removable_now(p)] == []


def test_a_hook_becomes_removable_only_when_replacement_proof_and_full_coverage_all_hold():
    base = mm.HOOKS["runtime/hooks/meta/on-edit-enforce.py"]
    for patch in (
        {"covers_whole_duty": True, "proof": ()},
        {"covers_whole_duty": True, "replacement": None},
        {"covers_whole_duty": False},
        {"covers_whole_duty": True, "role": "telemetry"},
    ):
        entry = dataclasses.replace(base, **patch)
        assert not removable(entry), patch
    assert removable(dataclasses.replace(base, covers_whole_duty=True))


def removable(entry: mm.HookEntry) -> bool:
    saved = mm.HOOKS.get("probe")
    mm.HOOKS["probe"] = entry
    try:
        return mm.removable_now("probe")
    finally:
        if saved is None:
            del mm.HOOKS["probe"]
        else:
            mm.HOOKS["probe"] = saved


def scripts_in_config(config: Path) -> set[str]:
    return scripts_named_by(config)


@pytest.mark.parametrize("config", HOOK_CONFIGS, ids=lambda p: p.parent.name + "/" + p.name)
def test_an_enforcement_hook_that_is_not_removable_is_still_in_every_shipped_hook_configuration(
    config,
):
    for rel in mm.enforcement_hooks():
        if not mm.removable_now(rel):
            assert Path(rel).name in scripts_in_config(config), (rel, config.name)


def test_the_configuration_check_would_notice_a_dropped_hook(tmp_path):
    kept = tmp_path / "hooks.json"
    kept.write_text(json.dumps({"hooks": "python on-edit-enforce.py"}), encoding="utf-8")
    dropped = tmp_path / "hooks2.json"
    dropped.write_text(json.dumps({"hooks": "python on-other.py"}), encoding="utf-8")
    assert "on-edit-enforce.py" in scripts_in_config(kept)
    assert "on-edit-enforce.py" not in scripts_in_config(dropped)


def test_every_plugin_component_and_the_install_path_are_mapped():
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    manifest = json.loads(
        (ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8")
    )
    components = set(plugin["components"])
    assert components, "plugin.json lists no component"
    assert components <= set(mm.MARKETPLACE), sorted(components - set(mm.MARKETPLACE))
    sources = [p["source"]["path"] for p in manifest["plugins"]]
    assert sources == ["dist/plugin"], sources
    assert {"install-path", "hook-install"} <= set(mm.MARKETPLACE)
    for key in components:
        assert (ROOT / "dist" / "plugin" / key).exists(), key
    for entry in mm.MARKETPLACE.values():
        assert entry.in_managed_run and entry.moves_when


def test_the_plugin_ships_no_hook_so_the_hook_install_function_is_separate_from_it():
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert "hooks" not in plugin and "hooks" not in plugin["components"]
    assert not (ROOT / "dist" / "plugin" / "hooks").exists()


def admission_modules() -> list[Path]:
    return sorted(p for p in PACKAGE.rglob("*.py") if p.name != "migration_map.py")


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
    assert hook_references("import emitters.claude_code.run\n")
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


DOCS = ROOT / "docs" / "verified-runs"


def table_rows(text: str, header_start: str) -> list[list[str]]:
    rows, inside = [], False
    for line in text.splitlines():
        if line.startswith(header_start):
            inside = True
            continue
        if inside and line.startswith("|---"):
            continue
        if inside and line.startswith("|"):
            rows.append([c.strip() for c in line.strip().strip("|").split("|")])
        elif inside:
            break
    return rows


def test_the_migration_document_lists_every_hook_with_the_role_the_map_gives_it():
    rows = table_rows((DOCS / "migration.md").read_text(encoding="utf-8"), "| Hook script")
    documented = {r[0].strip("`"): r[1] for r in rows}
    assert documented == {path: entry.role for path, entry in mm.HOOKS.items()}


def test_the_migration_document_lists_every_plugin_function_the_map_names():
    rows = table_rows((DOCS / "migration.md").read_text(encoding="utf-8"), "| Plugin function")
    keys = {r[0].split(":")[0].strip("`") for r in rows}
    assert keys == set(mm.MARKETPLACE)


def test_the_migration_document_says_nothing_is_removable_exactly_when_the_map_does():
    text = (DOCS / "migration.md").read_text(encoding="utf-8")
    assert "**Nothing is removable today.**" in text
    assert [p for p in mm.HOOKS if mm.removable_now(p)] == []


def test_every_flag_the_user_guide_shows_exists_on_the_command():
    import argparse

    from interfaces.cli.commands import verified_run

    parser = argparse.ArgumentParser()
    verified_run.register(parser.add_subparsers(dest="command"))
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    verb = next(
        a for a in sub.choices["verified-run"]._actions if isinstance(a, argparse._SubParsersAction)
    )
    known = {opt for p in verb.choices.values() for a in p._actions for opt in a.option_strings}
    guide = (DOCS / "user-guide.md").read_text(encoding="utf-8")
    examples = "\n".join(re.findall(r"```\n(.*?)```", guide, flags=re.S))
    shown = set(re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", examples))
    assert shown and shown <= known, sorted(shown - known)
    assert {"--check", "--max-attempts", "--request", "--repo"} <= shown
    prose = set(re.findall(r"`(--[a-z][a-z-]+)`", guide)) - {"--setting-sources"}
    assert prose <= known, sorted(prose - known)
