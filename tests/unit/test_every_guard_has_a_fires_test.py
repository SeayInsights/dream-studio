"""Every guard names a test that plants a violation and sees it refused.

The failure this repository repeats is a correct check wired to nothing: a gate no push
runs, a rule whose enforcer was renamed, a detector that reports clean because its pattern
never matched. A guard counts only once a test has proved it fires.

THE GUARDS ARE DERIVED FROM THE CODE, never listed by hand:

    gate:<id>            every gate in canonical/policies/pre-push.yaml
    rule:<id>            every rule in canonical/rules.yml that claims an enforcer
    module:core.gates.X  every core/gates module a manifest runs (pre-push.yaml commands and
                         the `run:` steps of .github/workflows/*.yml, as `-m core.gates.X`
                         or `core/gates/X.py`)

`canonical/policies/guard-fires-tests.yaml` maps each guard to the pytest node ids of the
tests that plant its violation. This module fails when a derived guard has no entry, when an
entry names no guard, and when a mapped node is not one a default pytest run collects
(resolved by running `pytest --collect-only`, never by reading the file as text). There is no
exemption list and no baseline: an entry has two keys, `guard` and `fires`.

WHAT THIS CANNOT CHECK is whether a mapped test really plants and refuses. A reviewer reads
that; the criterion per family is in the inventory's header. What it does check is every
cheap way a mapping goes false: the node is gone, renamed, parametrised away, marked
install_check (never collected by default), unconditionally skipped or xfailed, or is a test
in this very file.

The gate lives in this test rather than in `core/gates` because nothing but a push or a CI run
would call it; it is wired into the `pin-tests` pre-push gate and the pr-smoke test step.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
INVENTORY = Path("canonical") / "policies" / "guard-fires-tests.yaml"
THIS_FILE = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()

#: The only keys an inventory entry may carry. A third key is where an exemption would go.
ENTRY_KEYS = frozenset({"guard", "fires"})

_MODULE_RUN = re.compile(r"-m\s+core\.gates\.(\w+)|core/gates/(\w+)\.py")
_NODE_FILE = re.compile(r"^(?P<file>[^:\s]+\.py)::")

# ---------------------------------------------------------------------------------------
# Deriving the guards
# ---------------------------------------------------------------------------------------


def _gates(root: Path) -> list[str]:
    manifest = yaml.safe_load((root / "canonical/policies/pre-push.yaml").read_text("utf-8"))
    return [f"gate:{gate['id']}" for gate in manifest["gates"]]


def _rules(root: Path) -> list[str]:
    register = yaml.safe_load((root / "canonical/rules.yml").read_text("utf-8"))
    return [f"rule:{rule['id']}" for rule in register["rules"] if rule.get("enforced_by")]


def _manifest_commands(root: Path) -> list[str]:
    """Every command line a manifest runs, as one string each."""
    commands: list[str] = []
    manifest = yaml.safe_load((root / "canonical/policies/pre-push.yaml").read_text("utf-8"))
    for gate in manifest["gates"]:
        commands.append(" ".join(str(part) for part in gate.get("command") or []))
    for workflow in sorted((root / ".github" / "workflows").glob("*.yml")):
        document = yaml.safe_load(workflow.read_text("utf-8")) or {}
        for job in (document.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                if isinstance(step, dict) and isinstance(step.get("run"), str):
                    commands.append(step["run"])
    return commands


def _modules(root: Path) -> tuple[list[str], list[str]]:
    """(guards, problems): the gate modules a manifest runs, and any that are not there."""
    names: set[str] = set()
    for command in _manifest_commands(root):
        for match in _MODULE_RUN.finditer(command):
            names.add(match.group(1) or match.group(2))
    problems = [
        f"a manifest runs core.gates.{name}, which does not exist"
        for name in sorted(names)
        if not (root / "core" / "gates" / f"{name}.py").is_file()
    ]
    return [f"module:core.gates.{name}" for name in sorted(names)], problems


def derive_guards(root: Path) -> tuple[list[str], list[str]]:
    """(guards, problems) read from the code under ``root``."""
    modules, problems = _modules(root)
    return [*_gates(root), *_rules(root), *modules], problems


# ---------------------------------------------------------------------------------------
# Reading the inventory
# ---------------------------------------------------------------------------------------


def read_inventory(path: Path) -> tuple[dict[str, list[str]], list[str]]:
    """(guard -> node ids, problems with the file's shape)."""
    problems: list[str] = []
    document = yaml.safe_load(path.read_text("utf-8"))
    entries = document.get("guards") if isinstance(document, dict) else None
    if not isinstance(entries, list) or not entries:
        return {}, [f"{path.name} has no `guards` list"]
    mapping: dict[str, list[str]] = {}
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            problems.append(f"entry #{index} is not a mapping")
            continue
        name = entry.get("guard")
        extra = sorted(set(entry) - ENTRY_KEYS)
        if extra:
            problems.append(f"{name}: carries {extra}; an entry has only `guard` and `fires`")
        fires = entry.get("fires")
        if not isinstance(name, str) or not name:
            problems.append(f"entry #{index} names no guard")
            continue
        if not isinstance(fires, list) or not fires or not all(isinstance(n, str) for n in fires):
            problems.append(f"{name}: `fires` is not a non-empty list of node ids")
            continue
        if name in mapping:
            problems.append(f"{name}: appears twice")
        mapping[name] = list(fires)
    return mapping, problems


# ---------------------------------------------------------------------------------------
# Resolving nodes with pytest itself
# ---------------------------------------------------------------------------------------

_COLLECTED: dict[tuple[Path, str], tuple[set[str], str]] = {}


def collect_file_nodes(root: Path, files: list[str]) -> dict[str, set[str]]:
    """The node ids a default pytest run collects from each file, by running pytest.

    Same selection as the repository's own addopts (`-m 'not install_check'`), so a test the
    default run never collects is not found here either. One subprocess for every file not
    asked about before; the answers are kept for the session.
    """
    wanted = [f for f in files if (root, f) not in _COLLECTED]
    if wanted:
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                "-o",
                "addopts=",
                "-m",
                "not install_check",
                "-p",
                "no:cacheprovider",
                *wanted,
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
        )
        found: dict[str, set[str]] = {f: set() for f in wanted}
        for line in run.stdout.splitlines():
            match = _NODE_FILE.match(line.strip())
            if match and match.group("file") in found:
                found[match.group("file")].add(line.strip())
        errors = "\n".join(
            line for line in run.stdout.splitlines() if line.startswith(("ERROR", "E  "))
        )
        for file, nodes in found.items():
            _COLLECTED[(root, file)] = (nodes, errors)
    return {f: _COLLECTED[(root, f)][0] for f in files}


def _collection_errors(root: Path, file: str) -> str:
    return _COLLECTED.get((root, file), (set(), ""))[1]


# ---------------------------------------------------------------------------------------
# A node a run would not really run
# ---------------------------------------------------------------------------------------

_UNCONDITIONAL = re.compile(r"^(?:pytest\.)?mark\.(?:skip|xfail)\b|^pytest\.mark\.(?:skip|xfail)\b")


def _is_unconditional_skip(decorator: ast.expr) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    return bool(_UNCONDITIONAL.match(ast.unparse(target)))


def unconditionally_skipped(root: Path, node_id: str) -> bool:
    """True when the node, its class or its module is marked skip or xfail outright.

    `skipif` is conditional and stays legal; `-m` selection is already handled by collection.
    """
    path, _, rest = node_id.partition("::")
    tree = ast.parse((root / path).read_text("utf-8"))
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in statement.targets
        ):
            values = (
                statement.value.elts
                if isinstance(statement.value, (ast.List, ast.Tuple))
                else [statement.value]
            )
            if any(_is_unconditional_skip(v) for v in values):
                return True
    scope: list[ast.stmt] = tree.body
    for part in rest.split("::"):
        name = part.split("[", 1)[0]
        hit = next(
            (
                s
                for s in reversed(scope)
                if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and s.name == name
            ),
            None,
        )
        if hit is None:
            return False
        if any(_is_unconditional_skip(d) for d in hit.decorator_list):
            return True
        scope = hit.body
    return False


# ---------------------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------------------


def problems_with(root: Path, inventory: Path, *, resolve_nodes: bool = True) -> list[str]:
    """Every way the inventory at ``inventory`` fails to cover the guards derived from ``root``."""
    guards, problems = derive_guards(root)
    mapping, shape = read_inventory(inventory)
    problems = [*problems, *shape]

    for guard in guards:
        if guard not in mapping:
            problems.append(
                f"{guard}: no test is named that plants its violation and sees it refused"
            )
    for guard in mapping:
        if guard not in guards:
            problems.append(
                f"{guard}: the inventory names a guard that no manifest or rule declares"
            )

    if resolve_nodes:
        files = sorted(
            {
                m.group("file")
                for nodes in mapping.values()
                for n in nodes
                if (m := _NODE_FILE.match(n))
            }
        )
        collected = collect_file_nodes(root, files)
        for guard, nodes in mapping.items():
            for node in nodes:
                match = _NODE_FILE.match(node)
                if match is None:
                    problems.append(f"{guard}: {node!r} is not a pytest node id (file::test)")
                    continue
                file = match.group("file")
                if file == THIS_FILE:
                    problems.append(f"{guard}: {node} is a test of this gate, not of the guard")
                elif node not in collected[file]:
                    detail = _collection_errors(root, file)
                    problems.append(
                        f"{guard}: {node} is not collected by a default pytest run"
                        + (f" ({detail.splitlines()[0]})" if detail and not collected[file] else "")
                    )
                elif unconditionally_skipped(root, node):
                    problems.append(
                        f"{guard}: {node} is skipped or xfailed outright, so it fires nothing"
                    )
    return problems


def test_every_gate_and_rule_names_a_test_that_plants_its_violation():
    guards, derivation = derive_guards(REPO_ROOT)
    assert not derivation, derivation
    assert {g.split(":", 1)[0] for g in guards} == {
        "gate",
        "rule",
        "module",
    }, "a family of guards derived to nothing, so it would pass by checking nothing"
    problems = problems_with(REPO_ROOT, REPO_ROOT / INVENTORY)
    assert not problems, (
        f"{len(problems)} guard(s) have no fires-test, or a mapped test that is not one:\n  "
        + "\n  ".join(problems)
    )


def _copy_inventory(tmp_path: Path, drop: str | None = None, rename: tuple[str, str] | None = None):
    document = yaml.safe_load((REPO_ROOT / INVENTORY).read_text("utf-8"))
    entries = document["guards"]
    if drop is not None:
        entries = [e for e in entries if e["guard"] != drop]
        assert len(entries) == len(document["guards"]) - 1, f"{drop} was not in the inventory"
    if rename is not None:
        old, new = rename
        for entry in entries:
            entry["fires"] = [new if n == old else n for n in entry["fires"]]
    target = tmp_path / "guard-fires-tests.yaml"
    target.write_text(yaml.safe_dump({"version": 1, "guards": entries}), encoding="utf-8")
    return target


def test_a_guard_with_no_fires_test_fails_the_gate(tmp_path):
    """Mutation check: take one mapping out of a copy and the gate names the guard it lost.

    One guard of each family, so the three derivations are each shown to be consulted.
    """
    assert problems_with(REPO_ROOT, _copy_inventory(tmp_path), resolve_nodes=False) == []
    guards, _ = derive_guards(REPO_ROOT)
    for family in ("gate", "rule", "module"):
        victim = next(g for g in guards if g.startswith(f"{family}:"))
        copy = _copy_inventory(tmp_path, drop=victim)
        problems = problems_with(REPO_ROOT, copy, resolve_nodes=False)
        assert [p for p in problems if p.startswith(victim)] == [
            f"{victim}: no test is named that plants its violation and sees it refused"
        ], problems
        assert len(problems) == 1, problems


def test_a_mapping_that_names_a_test_no_run_collects_fails_the_gate_naming_the_guard(tmp_path):
    """The other way a mapping goes false: the node is renamed, deleted or never collected."""
    mapping, _ = read_inventory(REPO_ROOT / INVENTORY)
    guard = "gate:locale-decode"
    node = mapping[guard][0]
    ghost = node.replace("::test_", "::test_that_was_renamed_")
    problems = problems_with(REPO_ROOT, _copy_inventory(tmp_path, rename=(node, ghost)))
    assert any(p.startswith(f"{guard}: {ghost} is not collected") for p in problems), problems


def test_an_inventory_entry_for_a_guard_nothing_declares_fails_the_gate(tmp_path):
    document = yaml.safe_load((REPO_ROOT / INVENTORY).read_text("utf-8"))
    document["guards"].append({"guard": "gate:was-removed", "fires": [f"{THIS_FILE}::x"]})
    copy = tmp_path / "inventory.yaml"
    copy.write_text(yaml.safe_dump(document), encoding="utf-8")
    problems = problems_with(REPO_ROOT, copy, resolve_nodes=False)
    assert any(p.startswith("gate:was-removed: the inventory names a guard") for p in problems)


def test_a_test_marked_skip_is_not_a_fires_test(tmp_path):
    (tmp_path / "test_m.py").write_text(
        "import pytest\n\n\n@pytest.mark.skip(reason='later')\ndef test_a():\n    pass\n\n\n"
        "@pytest.mark.skipif(False, reason='conditional')\ndef test_b():\n    pass\n\n\n"
        "@pytest.mark.xfail\nclass TestC:\n    def test_c(self):\n        pass\n",
        encoding="utf-8",
    )
    assert unconditionally_skipped(tmp_path, "test_m.py::test_a")
    assert not unconditionally_skipped(tmp_path, "test_m.py::test_b")
    assert unconditionally_skipped(tmp_path, "test_m.py::TestC::test_c")


def test_no_guard_is_exempt():
    """No exemption list, no baseline, no guard counted by a smaller rule than the rest.

    The inventory has two keys per entry and nothing else; every guard derived from the code
    maps to at least one test that a default run collects; and the only rules outside the
    count are the ones the register itself declares guidance or unenforced (and pins).
    """
    mapping, shape = read_inventory(REPO_ROOT / INVENTORY)
    assert not shape, shape
    document = yaml.safe_load((REPO_ROOT / INVENTORY).read_text("utf-8"))
    assert set(document) <= {"name", "description", "version", "guards"}, (
        "the inventory grew a top-level key; an exemption or baseline list would live there: "
        f"{sorted(set(document))}"
    )
    for entry in document["guards"]:
        assert set(entry) == {
            "guard",
            "fires",
        }, f"{entry.get('guard')} carries keys beyond guard and fires: {sorted(entry)}"
    guards, derivation = derive_guards(REPO_ROOT)
    assert not derivation, derivation
    uncovered = [g for g in guards if not mapping.get(g)]
    assert not uncovered, f"guards with no fires-test: {uncovered}"
    assert sorted(mapping) == sorted(guards), "the inventory and the derived guards differ"

    register = yaml.safe_load((REPO_ROOT / "canonical/rules.yml").read_text("utf-8"))
    outside = [r for r in register["rules"] if not r.get("enforced_by")]
    assert outside, "no rule is outside the count; the classification this relies on is gone"
    for rule in outside:
        assert rule.get("guidance") is True or rule.get("unenforced"), (
            f"rule {rule['id']} claims no enforcer and is neither guidance nor declared "
            "unenforced, so it would be counted by nothing"
        )
        assert f"rule:{rule['id']}" not in mapping
