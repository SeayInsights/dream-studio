"""Can the tests mapped to a function fail? Sampled mutation of the function, run against those tests (work order 31e0eacd).

A test that passes against a deliberately broken version of the function it is mapped to says nothing about that
function. For each function with a contract, this module makes a bounded set of small breaking changes to a COPY of the
captured tree (flip an operator or a comparison, move a constant, drop a negation, return nothing), runs the mapped tests
against each, and counts the mapped tests only if they fail on at least one of them and pass on the unchanged copy.

WHAT THIS SHOWS. That the tests are sensitive to some change in the function. It does not show they are sensitive to
every change: a mutant that survives may be equivalent to the original, or the tests may be weak. A function too small
to yield a mutant has no such evidence and is reported as ``no_mutants``, not as effective.
"""

from __future__ import annotations

import ast
import copy
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from core.verified_runs.check_runner import ENV_NAMES, pytest_argv
from core.verified_runs.proc import run_bounded
from core.verified_runs.protected_checks import DEFAULT_IMAGE, IsolationUnavailable, run_isolated
from core.verified_runs.providers.base import PROVIDER_ENV
from core.verified_runs.pyfunctions import split_occurrence

_BIN = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.Add,
    ast.Div: ast.Mult,
    ast.FloorDiv: ast.Mult,
    ast.Mod: ast.Mult,
}
_CMP = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.GtE,
    ast.LtE: ast.Gt,
    ast.Gt: ast.LtE,
    ast.GtE: ast.Lt,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}
_BOOL = {ast.And: ast.Or, ast.Or: ast.And}


@dataclass(frozen=True)
class Mutant:
    description: str
    source: str


def _find_function(tree: ast.Module, qualname: str) -> ast.AST | None:
    """The definition ``qualname`` names, ``name#2`` being the second definition of ``name`` in its scope."""
    scope: list[ast.stmt] = tree.body
    base, occurrence = split_occurrence(qualname)
    parts = base.split(".")
    for part in parts[:-1]:
        scope = next((n.body for n in scope if isinstance(n, ast.ClassDef) and n.name == part), [])
    matches = [
        n
        for n in scope
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == parts[-1]
    ]
    return matches[occurrence - 1] if len(matches) >= occurrence else None


def _sites(fn: ast.AST) -> list[tuple[int, str]]:
    """(position in ast.walk order, description) of every place a mutation can be made."""
    out: list[tuple[int, str]] = []
    for index, node in enumerate(ast.walk(fn)):
        line = getattr(node, "lineno", "?")
        if isinstance(node, (ast.BinOp, ast.AugAssign)) and type(node.op) in _BIN:
            out.append(
                (index, f"line {line}: {type(node.op).__name__} -> {_BIN[type(node.op)].__name__}")
            )
        elif isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _CMP:
            out.append(
                (
                    index,
                    f"line {line}: {type(node.ops[0]).__name__} -> {_CMP[type(node.ops[0])].__name__}",
                )
            )
        elif isinstance(node, ast.BoolOp) and type(node.op) in _BOOL:
            out.append(
                (index, f"line {line}: {type(node.op).__name__} -> {_BOOL[type(node.op)].__name__}")
            )
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            out.append((index, f"line {line}: drop a negation"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, (int, bool)):
            out.append((index, f"line {line}: constant {node.value!r} changed"))
        elif (
            isinstance(node, ast.Return)
            and node.value is not None
            and not (isinstance(node.value, ast.Constant) and node.value.value is None)
        ):
            out.append((index, f"line {line}: return nothing"))
    return out


def _apply(tree: ast.Module, qualname: str, index: int) -> None:
    fn = _find_function(tree, qualname)
    nodes = list(ast.walk(fn))
    node = nodes[index]
    if isinstance(node, (ast.BinOp, ast.AugAssign)):
        node.op = _BIN[type(node.op)]()
    elif isinstance(node, ast.Compare):
        node.ops = [_CMP[type(node.ops[0])]()]
    elif isinstance(node, ast.BoolOp):
        node.op = _BOOL[type(node.op)]()
    elif isinstance(node, ast.UnaryOp):
        _replace(fn, node, node.operand)
    elif isinstance(node, ast.Constant):
        node.value = (not node.value) if isinstance(node.value, bool) else node.value + 1
    elif isinstance(node, ast.Return):
        node.value = ast.Constant(value=None)


def _replace(root: ast.AST, old: ast.AST, new: ast.AST) -> None:
    for parent in ast.walk(root):
        for name, value in ast.iter_fields(parent):
            if value is old:
                setattr(parent, name, new)
            elif isinstance(value, list):
                for i, item in enumerate(value):
                    if item is old:
                        value[i] = new


def generate_mutants(source: str, qualname: str, limit: int = 12) -> list[Mutant]:
    """Up to ``limit`` single-change mutants of the function, spread across the sites rather than taken from the top."""
    tree = ast.parse(source)
    fn = _find_function(tree, qualname)
    if fn is None:
        return []
    sites = _sites(fn)
    if len(sites) > limit:
        step = len(sites) / limit
        sites = [sites[int(i * step)] for i in range(limit)]
    mutants = []
    for index, description in sites:
        clone = copy.deepcopy(tree)
        _apply(clone, qualname, index)
        mutants.append(Mutant(description, ast.unparse(ast.fix_missing_locations(clone))))
    return mutants


@dataclass
class Effectiveness:
    function: str
    status: str  # effective | ineffective | no_mutants | baseline_failed
    killed: int = 0
    tried: int = 0
    surviving: list[str] = field(default_factory=list)
    detail: str = ""


def _run_tests(
    root: Path,
    test_ids: list[str],
    timeout_s: float,
    *,
    isolated: bool = False,
    check_image: str | None = None,
) -> tuple[bool, int | None]:
    env = {n: os.environ[n] for n in ENV_NAMES if n in os.environ}
    env.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "PYTHONPATH": str(root),
            PROVIDER_ENV: "1",  # this runs provider-written tests: the owner commands must refuse it
        }
    )
    ran = (
        run_isolated(
            root, pytest_argv(*test_ids), image=check_image or DEFAULT_IMAGE, timeout_s=timeout_s
        )
        if isolated
        else run_bounded(pytest_argv(*test_ids), root, env, timeout_s)
    )
    return ran.timed_out, ran.exit_code


def measure_effectiveness(
    workspace: Path,
    function_key: str,
    test_ids: list[str],
    limit: int = 12,
    timeout_s: float = 120.0,
    *,
    isolated: bool = False,
    check_image: str | None = None,
) -> Effectiveness:
    """Run ``test_ids`` against the unchanged copy and against mutants of ``function_key`` (``path::qualname``)."""
    path, _, qualname = function_key.partition("::")
    result = Effectiveness(function_key, "no_mutants")
    source = (workspace / path).read_text(encoding="utf-8")
    mutants = generate_mutants(source, qualname, limit)
    if not mutants:
        result.detail = "the function has nothing small enough to change, so the tests were not shown able to fail"
        return result
    with tempfile.TemporaryDirectory(prefix="studio-mutation-") as tmp:
        root = Path(tmp) / "tree"
        shutil.copytree(
            workspace, root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache")
        )
        try:
            timed_out, code = _run_tests(
                root, test_ids, timeout_s, isolated=isolated, check_image=check_image
            )
        except IsolationUnavailable as exc:
            result.status, result.detail = "isolation_unavailable", str(exc)
            return result
        if timed_out or code != 0:
            result.status, result.detail = (
                "baseline_failed",
                "the mapped tests do not pass on the unchanged function",
            )
            return result
        for mutant in mutants:
            (root / path).write_text(mutant.source, encoding="utf-8")
            try:
                timed_out, code = _run_tests(
                    root, test_ids, timeout_s, isolated=isolated, check_image=check_image
                )
            except IsolationUnavailable as exc:
                result.status, result.detail = "isolation_unavailable", str(exc)
                return result
            result.tried += 1
            if timed_out or code == 1:
                result.killed += 1
            elif code == 0:
                result.surviving.append(mutant.description)
    result.status = "effective" if result.killed else "ineffective"
    result.detail = (
        f"the mapped tests failed on {result.killed} of {result.tried} changes to the function"
        if result.killed
        else f"the mapped tests passed against all {result.tried} deliberately broken versions: {'; '.join(result.surviving[:4])}"
    )
    return result
