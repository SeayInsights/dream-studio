"""The verification-status page may only call a claim verified by a test that exists.

The page is the report of what the harness work established. A row that cites a test which was renamed, deleted or
never written would be a claim nothing backs, so the checker resolves every citation and the tests run it on the real
page and on mutated copies.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs" / "verified-runs" / "verification-status.md"
BASES = {"verified by test", "design assumption", "open"}


def rows(text: str) -> list[list[str]]:
    out, inside = [], False
    for line in text.splitlines():
        if line.startswith("| Claim"):
            inside = True
            continue
        if inside and line.startswith("|---"):
            continue
        if inside and line.startswith("|"):
            out.append([c.strip() for c in line.strip().strip("|").split("|")])
        elif inside:
            break
    return out


def _own_nodes(fn: ast.AST):
    """Every node of a function's own body: not the bodies of functions, lambdas or classes defined inside it."""
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))


def _is_pytest_call(node: ast.AST, names: set[str]) -> bool:
    called = node.func if isinstance(node, ast.Call) else None
    return (
        isinstance(called, ast.Attribute)
        and called.attr in names
        and isinstance(called.value, ast.Name)
        and called.value.id == "pytest"
    )


def _is_switched_off(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Decorated ``@pytest.mark.skip`` or ``xfail``: it never fails the run, whatever it asserts."""
    for decorator in fn.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute) and target.attr in {"skip", "xfail"}:
            return True
    return False


def _can_fail(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """An ``assert`` of something that is not a constant, a ``pytest.raises`` or a ``pytest.fail``, in its own body."""
    for node in _own_nodes(fn):
        if isinstance(node, ast.Assert) and not isinstance(node.test, ast.Constant):
            return True
        if _is_pytest_call(node, {"raises", "fail"}):
            return True
    return False


def citable_tests(path: Path) -> dict[str, str | None]:
    """The tests a row may cite in ``path``, each with the reason it should not be cited, or ``None``.

    A test is a ``test*`` function at the top of the module or in a class there. A nested function, a helper and a
    function pytest does not collect are not tests, so citing one proves nothing.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: dict[str, str | None] = {}
    candidates = [n for n in tree.body]
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            candidates.extend(node.body)
    for fn in candidates:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not fn.name.startswith(
            "test"
        ):
            continue
        if _is_switched_off(fn):
            found[fn.name] = "is skipped or expected to fail, so it never fails the run"
        elif not _can_fail(fn):
            found[fn.name] = "asserts nothing that can be false, so it cannot fail"
        else:
            found[fn.name] = None
    return found


def problems(text: str, root: Path = ROOT) -> list[str]:
    found: list[str] = []
    table = rows(text)
    if not table:
        return ["no rows found"]
    for cells in table:
        if len(cells) != 3:
            found.append(f"row with {len(cells)} cells: {cells[:1]}")
            continue
        claim, basis, evidence = cells
        if basis not in BASES:
            found.append(f"{claim[:50]}: basis {basis!r} is not one of {sorted(BASES)}")
        if not evidence:
            found.append(f"{claim[:50]}: no evidence or reason")
        if basis == "verified by test":
            nodes = [n.strip() for n in evidence.split(";") if n.strip()]
            if not nodes:
                found.append(f"{claim[:50]}: verified with no test cited")
            for node in nodes:
                path, _, name = node.partition("::")
                file = root / path
                if not name or not file.is_file():
                    found.append(f"{claim[:50]}: {node} is not a test node in an existing file")
                else:
                    tests = citable_tests(file)
                    if name not in tests:
                        found.append(f"{claim[:50]}: {path} defines no test named {name}")
                    elif tests[name] is not None:
                        found.append(f"{claim[:50]}: {path}::{name} {tests[name]}")
    return found


def test_every_verified_row_cites_tests_that_exist():
    assert problems(PAGE.read_text(encoding="utf-8")) == []


def test_the_page_has_all_three_kinds_of_row_and_is_not_trivially_short():
    table = rows(PAGE.read_text(encoding="utf-8"))
    assert len(table) >= 40
    assert {r[1] for r in table} == BASES


def test_the_checker_rejects_a_renamed_test_a_missing_file_a_missing_citation_and_a_new_basis():
    good = "| Claim | Basis | Evidence or reason |\n|---|---|---|\n"
    node = "tests/unit/test_verified_run_status.py::test_every_verified_row_cites_tests_that_exist"
    assert problems(good + f"| c | verified by test | {node} |\n") == []
    assert problems(
        good + "| c | verified by test | tests/unit/test_verified_run_status.py::test_nope |\n"
    )
    assert problems(good + "| c | verified by test | tests/unit/none.py::test_x |\n")
    assert problems(good + "| c | verified by test | no citation here |\n")
    assert problems(good + "| c | proven | whatever |\n")
    assert problems(good + "| c | open |  |\n")


def test_no_row_says_a_test_proves_the_system_correct():
    text = PAGE.read_text(encoding="utf-8").lower()
    for phrase in ("proves the code is correct", "guarantees correctness", "is immutable"):
        assert phrase not in text


_CITED_FILE = """
import pytest


def test_real():
    value = len("ab")
    assert value == 2


def test_raises():
    with pytest.raises(ValueError):
        int("x")


def test_trivial():
    assert True


@pytest.mark.skip
def test_skipped():
    assert 1 == 2


@pytest.mark.xfail(reason="x")
def test_expected_to_fail():
    assert 1 == 2


def test_outer():
    def test_inside():
        assert 1 == 2

    return None


def test_lambda_only():
    check = lambda: (_ for _ in ()).throw(AssertionError())
    return check


def _helper_that_asserts():
    assert 1 == 1


class TestGroup:
    def test_in_a_class(self):
        assert 1 == 1
"""


def _cited(tmp_path: Path, name: str) -> list[str]:
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_x.py").write_text(_CITED_FILE, encoding="utf-8")
    header = "| Claim | Basis | Evidence or reason |\n|---|---|---|\n"
    row = f"| c | verified by test | tests/unit/test_x.py::{name} |\n"
    return problems(header + row, root=tmp_path)


def test_the_checker_accepts_a_test_that_asserts_raises_or_sits_in_a_class(tmp_path):
    for name in ("test_real", "test_raises", "test_in_a_class"):
        assert _cited(tmp_path / name, name) == [], name


def test_the_checker_refuses_a_trivial_a_skipped_a_nested_or_a_helper_citation(tmp_path):
    """The eighth reviewer's four cases: each was accepted as 'verified by test' before."""
    for name in (
        "test_trivial",  # assert True
        "test_skipped",  # @pytest.mark.skip
        "test_expected_to_fail",  # @pytest.mark.xfail
        "test_outer",  # its only assert is in a function nothing calls
        "test_lambda_only",
        "test_inside",  # a nested function is not a test, even when it is named like one
        "_helper_that_asserts",  # not collected, so it never runs
    ):
        assert _cited(tmp_path / name, name), f"{name} was accepted"
