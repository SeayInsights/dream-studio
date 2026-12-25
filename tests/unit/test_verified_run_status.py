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


def defined_tests(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def asserting_tests(path: Path) -> set[str]:
    """The tests in ``path`` that can fail: they hold an ``assert``, a ``pytest.raises`` or a ``pytest.fail``."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            called = node.func if isinstance(node, ast.Call) else None
            if isinstance(node, ast.Assert) or (
                isinstance(called, ast.Attribute)
                and called.attr in {"raises", "fail"}
                and isinstance(called.value, ast.Name)
                and called.value.id == "pytest"
            ):
                out.add(fn.name)
                break
    return out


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
                elif name not in defined_tests(file):
                    found.append(f"{claim[:50]}: {path} defines no {name}")
                elif name not in asserting_tests(file):
                    found.append(f"{claim[:50]}: {path}::{name} asserts nothing, so it cannot fail")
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
