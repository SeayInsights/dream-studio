"""Derive every guard of the repository from its code, and check the fires-test inventory.

Used by ``tests/unit/test_every_guard_has_a_fires_test.py``, which is the gate. Everything here
takes a repository ``root`` so a test can build a small repository, plant one defect in it, and
see the checker name it.

THE GUARDS (identity -> where it comes from). None is typed in a list:

    gate:<id>              a gate in canonical/policies/pre-push.yaml
    rule:<id>              a rule in canonical/rules.yml that claims an enforcer (`enforced_by`)
    module:core.gates.X    a core/gates module a manifest runs (`-m core.gates.X` or
                           `core/gates/X.py` in a pre-push command or a workflow `run:` step) or
                           that is runnable on its own (`if __name__ == "__main__"`)
    pin:<test file>        a test file the `pin-tests` gate runs (each is its own contract)
    step:<wf>:<job>:<name> a `run:` step of a .github/workflows file
    hook:<id>              a hook of .pre-commit-config.yaml
    check:ci_gate:<name>   an entry of interfaces/cli/ci_gate.py CHECKS

An identity may be left out of the count only by naming it, with a reason, in the
``not_derived`` mapping the gate test pins. A stale entry there (naming nothing) fails, so a new
step or module cannot appear unclassified.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Iterable

import yaml

FAMILIES = ("gate", "rule", "module", "pin", "step", "hook", "check")

#: The only keys an inventory entry may carry. A third key is where an exemption would go.
ENTRY_KEYS = frozenset({"guard", "fires"})

#: A node may stand for at most this many guards of one family (a test of one gate may also be
#: the test of its module and of the rule it holds up, but not of two gates or two rules).
MAX_PER_FAMILY = 1

#: Test names that describe the clean half of a pair, never the planted half.
CONTROL_NAME = re.compile(
    r"(^|_)(control|untouched|unchanged|compliant|no_violation)(_|$)|"
    r"clean_(tree|input|case|repo|file|run|half)|accepts_the|still_passes|passes_the_same|"
    r"stays_allowed|is_clean",
    re.IGNORECASE,
)

_MODULE_RUN = re.compile(r"-m\s+core\.gates\.(\w+)|core/gates/(\w+)\.py")
_RUNNABLE = re.compile(r"""if\s+__name__\s*==\s*["']__main__["']""")
_NODE_FILE = re.compile(r"^(?P<file>[^:\s]+\.py)::")
_UNCONDITIONAL = re.compile(r"^pytest\.mark\.(?:skip|xfail)\b|^mark\.(?:skip|xfail)\b")


def _yaml(path: Path):
    return yaml.safe_load(path.read_text("utf-8"))


def _manifest(root: Path) -> dict:
    return _yaml(root / "canonical" / "policies" / "pre-push.yaml")


def _workflow_steps(root: Path) -> list[tuple[str, str, int, dict]]:
    """(workflow file, job, step number, step) for every step that has a `run:`."""
    found = []
    for workflow in sorted((root / ".github" / "workflows").glob("*.yml")):
        document = _yaml(workflow) or {}
        for job, body in (document.get("jobs") or {}).items():
            for number, step in enumerate(body.get("steps") or [], start=1):
                if isinstance(step, dict) and isinstance(step.get("run"), str):
                    found.append((workflow.name, job, number, step))
    return found


def _commands(root: Path) -> list[str]:
    commands = [
        " ".join(str(part) for part in gate.get("command") or [])
        for gate in _manifest(root)["gates"]
    ]
    commands += [step["run"] for _, _, _, step in _workflow_steps(root)]
    return commands


# ---------------------------------------------------------------------------------------
# The guards
# ---------------------------------------------------------------------------------------


def _gates(root: Path) -> list[str]:
    return [f"gate:{gate['id']}" for gate in _manifest(root)["gates"]]


def _rules(root: Path) -> list[str]:
    rules = _yaml(root / "canonical" / "rules.yml")["rules"]
    return [f"rule:{rule['id']}" for rule in rules if rule.get("enforced_by")]


def _modules(root: Path) -> tuple[list[str], list[str]]:
    names: set[str] = set()
    for command in _commands(root):
        for match in _MODULE_RUN.finditer(command):
            names.add(match.group(1) or match.group(2))
    problems = [
        f"a manifest runs core.gates.{name}, which does not exist"
        for name in sorted(names)
        if not (root / "core" / "gates" / f"{name}.py").is_file()
    ]
    for path in sorted((root / "core" / "gates").glob("*.py")):
        if _RUNNABLE.search(path.read_text("utf-8")):
            names.add(path.stem)
    return [f"module:core.gates.{n}" for n in sorted(names)], problems


def pin_files(root: Path, *, self_file: str | None = None) -> list[str]:
    gate = next((g for g in _manifest(root)["gates"] if g["id"] == "pin-tests"), None)
    if gate is None:
        return []
    return [
        str(part)
        for part in gate["command"]
        if str(part).endswith(".py") and str(part) != self_file
    ]


def _pins(root: Path, self_file: str | None) -> list[str]:
    return [f"pin:{f}" for f in pin_files(root, self_file=self_file)]


def _steps(root: Path) -> list[str]:
    return [
        f"step:{workflow}:{job}:{step.get('name') or f'step-{number}'}"
        for workflow, job, number, step in _workflow_steps(root)
    ]


def _hooks(root: Path) -> list[str]:
    path = root / ".pre-commit-config.yaml"
    if not path.is_file():
        return []
    document = _yaml(path) or {}
    return [
        f"hook:{hook['id']}"
        for repo in document.get("repos") or []
        for hook in repo.get("hooks") or []
    ]


def _checks(root: Path) -> list[str]:
    path = root / "interfaces" / "cli" / "ci_gate.py"
    if not path.is_file():
        return []
    for node in ast.parse(path.read_text("utf-8")).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "CHECKS" for t in node.targets
        ):
            return [
                f"check:ci_gate:{element.elts[0].value}"
                for element in node.value.elts
                if isinstance(element, ast.Tuple)
                and element.elts
                and isinstance(element.elts[0], ast.Constant)
            ]
    return []


def derive_guards(
    root: Path, *, not_derived: dict[str, str] | None = None, self_file: str | None = None
) -> tuple[list[str], list[str]]:
    """(guards, problems) read from the code under ``root``."""
    modules, problems = _modules(root)
    every = [
        *_gates(root),
        *_rules(root),
        *modules,
        *_pins(root, self_file),
        *_steps(root),
        *_hooks(root),
        *_checks(root),
    ]
    named = not_derived or {}
    for identity, reason in named.items():
        if identity not in every:
            problems.append(f"not_derived names {identity}, which nothing declares")
        if not isinstance(reason, str) or len(reason.strip()) < 20:
            problems.append(f"not_derived {identity}: the reason is a shrug")
    return [g for g in every if g not in named], problems


def require_families(guards: Iterable[str], families: Iterable[str]) -> list[str]:
    present = {g.split(":", 1)[0] for g in guards}
    return [f"no guard of family {f!r} was derived" for f in families if f not in present]


# ---------------------------------------------------------------------------------------
# The inventory
# ---------------------------------------------------------------------------------------


def read_inventory(path: Path) -> tuple[dict[str, list[str]], list[str]]:
    """(guard -> node ids, problems with the file's shape)."""
    problems: list[str] = []
    document = _yaml(path)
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
    default run never collects is not found here either. One subprocess for the files not asked
    about before; answers are kept for the session.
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


def collection_errors(root: Path, file: str) -> str:
    return _COLLECTED.get((root, file), (set(), ""))[1]


# ---------------------------------------------------------------------------------------
# A node a run would not really run
# ---------------------------------------------------------------------------------------


def _is_unconditional_skip(decorator: ast.expr) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    return bool(_UNCONDITIONAL.match(ast.unparse(target)))


def unconditionally_skipped(root: Path, node_id: str) -> bool:
    """True when the node, its class or its module is marked skip or xfail outright.

    `skipif` is conditional and stays legal; `-m` selection is handled by collection.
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
# Which pushes and CI steps run a file
# ---------------------------------------------------------------------------------------


def _pytest_targets(commands: Iterable[list[str]]) -> set[str]:
    targets: set[str] = set()
    for tokens in commands:
        if "pytest" in tokens:
            targets |= {t for t in tokens if "/" in t and not t.startswith("-")}
    return targets


def _covered(file: str, targets: set[str]) -> bool:
    return any(file == t or file.startswith(t.rstrip("/") + "/") for t in targets)


def pre_push_targets(root: Path) -> set[str]:
    return _pytest_targets(
        [[str(p) for p in g.get("command") or []] for g in _manifest(root)["gates"]]
    )


def pr_smoke_targets(root: Path) -> set[str]:
    return _pytest_targets(
        [step["run"].split() for wf, _, _, step in _workflow_steps(root) if wf == "ci.yml"]
    )


# ---------------------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------------------


def _relation_keys(guard: str, root: Path) -> set[str]:
    """Strings a test file about this gate or module must contain somewhere."""
    family, _, name = guard.partition(":")
    if family == "module":
        return {name.rsplit(".", 1)[-1]}
    if family != "gate":
        return set()
    gate = next(g for g in _manifest(root)["gates"] if g["id"] == name)
    keys = {name, name.replace("-", "_")}
    for part in gate.get("command") or []:
        text = str(part)
        if text.startswith("core.gates."):
            keys.add(text.rsplit(".", 1)[-1])
        elif text.endswith(".py") and not text.startswith("tests/"):
            keys.add(Path(text).stem)
    return keys


def problems_with(
    root: Path,
    inventory: Path,
    *,
    self_file: str,
    not_derived: dict[str, str] | None = None,
    resolve_nodes: bool = True,
    require_gate_sets: bool = True,
    families: Iterable[str] = FAMILIES,
) -> list[str]:
    """Every way the inventory fails to cover the guards derived from ``root``."""
    guards, problems = derive_guards(root, not_derived=not_derived, self_file=self_file)
    mapping, shape = read_inventory(inventory)
    problems = [*problems, *shape, *require_families(guards, families)]

    for guard in guards:
        if guard not in mapping:
            problems.append(
                f"{guard}: no test is named that plants its violation and sees it refused"
            )
    for guard in mapping:
        if guard not in guards:
            problems.append(f"{guard}: the inventory names a guard that nothing declares")

    users: dict[str, Counter] = {}
    for guard, nodes in mapping.items():
        for node in nodes:
            users.setdefault(node, Counter())[guard.split(":", 1)[0]] += 1
    for node, families in users.items():
        for family, count in families.items():
            if count > MAX_PER_FAMILY:
                problems.append(
                    f"{node}: stands for {count} guards of family {family!r}; a test plants "
                    "one violation, so it fires one guard of a family"
                )

    rule_enforcers: dict[str, list[str]] = {}
    if (root / "canonical" / "rules.yml").is_file():
        for rule in _yaml(root / "canonical" / "rules.yml")["rules"]:
            rule_enforcers[f"rule:{rule['id']}"] = list(rule.get("enforced_by") or [])

    if not resolve_nodes:
        return problems

    files = sorted(
        {m.group("file") for nodes in mapping.values() for n in nodes if (m := _NODE_FILE.match(n))}
    )
    collected = collect_file_nodes(root, files) if files else {}
    pre_push = pre_push_targets(root) if require_gate_sets else set()
    pr_smoke = pr_smoke_targets(root) if require_gate_sets else set()

    for guard, nodes in mapping.items():
        keys = _relation_keys(guard, root) if guard in guards else set()
        for node in nodes:
            match = _NODE_FILE.match(node)
            if match is None:
                problems.append(f"{guard}: {node!r} is not a pytest node id (file::test)")
                continue
            file = match.group("file")
            name = node.rsplit("::", 1)[-1]
            if file == self_file:
                problems.append(f"{guard}: {node} is a test of this gate, not of the guard")
            elif node not in collected[file]:
                detail = collection_errors(root, file)
                problems.append(
                    f"{guard}: {node} is not collected by a default pytest run"
                    + (f" ({detail.splitlines()[0]})" if detail and not collected[file] else "")
                )
            elif unconditionally_skipped(root, node):
                problems.append(
                    f"{guard}: {node} is skipped or xfailed outright, so it fires nothing"
                )
            if CONTROL_NAME.search(name):
                problems.append(f"{guard}: {name} reads as the clean half of a pair, not a plant")
            if keys and (root / file).is_file():
                text = (root / file).read_text("utf-8")
                if not any(k in text for k in keys):
                    problems.append(
                        f"{guard}: {file} never mentions {sorted(keys)}, so it is not about this guard"
                    )
            if guard in rule_enforcers and node not in rule_enforcers[guard]:
                problems.append(
                    f"{guard}: {node} is not one of the rule's own enforced_by nodes in rules.yml"
                )
            if require_gate_sets:
                if not _covered(file, pre_push):
                    problems.append(f"{guard}: {file} runs in no pre-push gate")
                if not _covered(file, pr_smoke):
                    problems.append(f"{guard}: {file} runs in no pr-smoke step")
    return problems
