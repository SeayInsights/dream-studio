"""Can the tests mapped to a function fail? Sampled mutation of the function, run against those tests (work order 31e0eacd).

A test that passes against a deliberately broken version of the function it is mapped to says nothing about that
function. For each function with a contract, this module makes a bounded set of small breaking changes to a COPY of the
captured tree (flip an operator or a comparison, move a constant, drop a negation, return nothing), runs the mapped tests
against each, and counts the mapped tests only if they fail on at least one of them and pass on the unchanged copy.

WHAT THIS SHOWS. That the tests are sensitive to some change in the function. It does not show they are sensitive to
every change: a mutant that survives may be equivalent to the original, or the tests may be weak. A function too small
to yield a mutant has no such evidence and is reported as ``no_mutants``, not as effective.

A different question, ``passes_without_the_change``: a test the candidate added is proof of this change only
when it fails with the implementation file restored to the recorded base. A pass on that restored run is not proof.
Mutating the candidate's copy does not answer it, because a test can fail on a mutant and still pass on the base.
"""

from __future__ import annotations

import ast
import copy
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from core.verified_runs.check_runner import ENV_NAMES, changed_scorer_paths, pytest_argv
from core.verified_runs.contract import find_test, pytest_node_id
from core.verified_runs.proc import run_bounded
from core.verified_runs.protected_checks import DEFAULT_IMAGE, IsolationUnavailable, run_isolated
from core.verified_runs.providers.base import PROVIDER_ENV
from core.verified_runs.pyfunctions import decode_source, read_source, split_occurrence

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
    check_backend: str = "docker",
    wsl_distro: str = "Ubuntu",
):
    """The pytest run. Callers use ``timed_out``, ``exit_code`` and ``output_tail``."""
    env = {n: os.environ[n] for n in ENV_NAMES if n in os.environ}
    env.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "PYTHONPATH": str(root),
            PROVIDER_ENV: "1",  # this runs provider-written tests: the owner commands must refuse it
        }
    )
    argv = pytest_argv(*(pytest_node_id(test_id) for test_id in test_ids))
    return (
        run_isolated(
            root,
            argv,
            image=check_image or DEFAULT_IMAGE,
            timeout_s=timeout_s,
            **(
                {"backend": check_backend, "wsl_distro": wsl_distro}
                if check_backend != "docker"
                else {}
            ),
        )
        if isolated
        else run_bounded(argv, root, env, timeout_s)
    )


def measure_effectiveness(
    workspace: Path,
    function_key: str,
    test_ids: list[str],
    limit: int = 12,
    timeout_s: float = 120.0,
    *,
    isolated: bool = False,
    check_image: str | None = None,
    check_backend: str = "docker",
    wsl_distro: str = "Ubuntu",
) -> Effectiveness:
    """Run ``test_ids`` against the unchanged copy and against mutants of ``function_key`` (``path::qualname``)."""
    path, _, qualname = function_key.partition("::")
    result = Effectiveness(function_key, "no_mutants")
    source, encoding = read_source(
        workspace / path
    )  # as Python reads it: a coding cookie or a BOM is not a crash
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
            ran = _run_tests(
                root,
                test_ids,
                timeout_s,
                isolated=isolated,
                check_image=check_image,
                check_backend=check_backend,
                wsl_distro=wsl_distro,
            )
        except IsolationUnavailable as exc:
            result.status, result.detail = "isolation_unavailable", str(exc)
            return result
        if ran.timed_out or ran.exit_code != 0:
            result.status, result.detail = (
                "baseline_failed",
                "the mapped tests do not pass on the unchanged function",
            )
            return result
        for mutant in mutants:
            (root / path).write_bytes(mutant.source.encode(encoding, errors="replace"))
            try:
                ran = _run_tests(
                    root,
                    test_ids,
                    timeout_s,
                    isolated=isolated,
                    check_image=check_image,
                    check_backend=check_backend,
                    wsl_distro=wsl_distro,
                )
            except IsolationUnavailable as exc:
                result.status, result.detail = "isolation_unavailable", str(exc)
                return result
            result.tried += 1
            if ran.timed_out or ran.exit_code == 1:
                result.killed += 1
            elif ran.exit_code == 0:
                result.surviving.append(mutant.description)
    result.status = "effective" if result.killed else "ineffective"
    result.detail = (
        f"the mapped tests failed on {result.killed} of {result.tried} changes to the function"
        if result.killed
        else f"the mapped tests passed against all {result.tried} deliberately broken versions: {'; '.join(result.surviving[:4])}"
    )
    return result


def _show_bytes(workspace: Path, spec: str) -> bytes | None:
    done = subprocess.run(
        ["git", "show", spec],
        cwd=str(workspace),
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        return None
    return done.stdout


def _new_test_ids(workspace: Path, base_commit: str, test_ids: list[str]) -> list[str]:
    """Node ids whose test is not in the tree at ``base_commit``."""
    new: list[str] = []
    for test_id in test_ids:
        path, _, name = test_id.partition("::")
        if not name:
            new.append(test_id)
            continue
        blob = _show_bytes(workspace, f"{base_commit}:{path}")
        if blob is None:
            new.append(test_id)
            continue
        try:
            found = find_test(decode_source(blob), name)
        except (UnicodeDecodeError, SyntaxError):
            new.append(test_id)
            continue
        if found is None:
            new.append(test_id)
    return new


def _write_base_blob(workspace: Path, copy: Path, base_commit: str, rel: str) -> None:
    blob = _show_bytes(workspace, f"{base_commit}:{rel}")
    dest = copy / rel
    if blob is None:
        if dest.is_file():
            dest.unlink()
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(blob)


def passes_without_the_change(
    workspace: Path,
    base_commit: str,
    function_key: str,
    test_ids: list[str],
    timeout_s: float = 120.0,
    *,
    isolated: bool = False,
    check_image: str | None = None,
    check_backend: str = "docker",
    wsl_distro: str = "Ubuntu",
) -> list[tuple[str, str]]:
    """New tests that do not fail when the implementation file is the base blob.

    Each pair is ``(test_id, reason)``. A test that already existed at ``base_commit`` is left out: this does not
    re-judge the suite the base already had. The run is a copy of the candidate tree with the implementation file,
    and any scorer file that differs from the base, written back from ``base_commit``. The candidate's copy of those
    files does not run.

    Exit 0 means the test passed without the change. Exit 1 or 2 means it did not pass. Pytest 9 also reports a
    collection error, such as the new module being absent, as exit 4 (``ERROR collecting``); that is the test not
    passing. The same exit 4 with no collection (the file or the node is missing) was not shown to fail.
    """
    impl, _, _ = function_key.partition("::")
    new_ids = _new_test_ids(workspace, base_commit, test_ids)
    if not impl or not new_ids:
        return []
    reasons: list[tuple[str, str]] = []
    runnable: list[str] = []
    for test_id in new_ids:
        if test_id.partition("::")[0] == impl:
            reasons.append(
                (
                    test_id,
                    "the new test is in the implementation file, so restoring that file removes it "
                    "and it was not shown to fail without the change",
                )
            )
        else:
            runnable.append(test_id)
    if not runnable:
        return reasons
    parent = Path(tempfile.mkdtemp(prefix="studio-base-impl-"))
    try:
        root = parent / "tree"
        shutil.copytree(
            workspace,
            root,
            ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"),
        )
        _write_base_blob(workspace, root, base_commit, impl)
        for name in changed_scorer_paths(workspace, base_commit, "HEAD"):
            if name != impl:
                _write_base_blob(workspace, root, base_commit, name)
        for test_id in runnable:
            reasons.extend(
                _restored_run(
                    root,
                    test_id,
                    timeout_s,
                    isolated=isolated,
                    check_image=check_image,
                    check_backend=check_backend,
                    wsl_distro=wsl_distro,
                )
            )
    finally:
        shutil.rmtree(parent, ignore_errors=True)
    return reasons


def _restored_run(
    root: Path,
    test_id: str,
    timeout_s: float,
    *,
    isolated: bool,
    check_image: str | None,
    check_backend: str = "docker",
    wsl_distro: str = "Ubuntu",
) -> list[tuple[str, str]]:
    not_shown = "was not shown to fail with the implementation restored to the recorded base"
    try:
        ran = _run_tests(
            root,
            [test_id],
            timeout_s,
            isolated=isolated,
            check_image=check_image,
            check_backend=check_backend,
            wsl_distro=wsl_distro,
        )
    except IsolationUnavailable as exc:
        return [(test_id, f"{not_shown} (the run could not start: {exc})")]
    if ran.timed_out or ran.exit_code is None:
        return [(test_id, f"{not_shown} (timed out)")]
    if ran.exit_code == 0:
        return [
            (
                test_id,
                "passes with the implementation restored to the recorded base, "
                "so it does not prove the change",
            )
        ]
    if _restored_run_failed(ran.exit_code, ran.output_tail):
        return []
    return [(test_id, f"{not_shown} (pytest exit {ran.exit_code})")]


def _restored_run_failed(code: int, output: str) -> bool:
    """The restored pytest run did not pass.

    Pytest 9 uses exit 4 both for a usage error and for a collection error. A collection error (the new module is
    gone, so the import fails) is the test failing without the change. A usage error that never collected is not.
    """
    if code in (1, 2):
        return True
    return code == 4 and "ERROR collecting" in output
