"""Python function extraction, normalization and diffing (work orders d0a24eaf and f4b0cb94).

Builds its own git repository in a temporary folder; reads nothing outside it.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

from core.verified_runs.isolation import capture, create_run_workspace
from core.verified_runs.pyfunctions import (
    analyze_capture,
    diff_functions,
    extract_functions,
    review_claims,
    similarity,
)


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def fns(src: str, path: str = "m.py"):
    return extract_functions(dedent(src), path)


def fp(src: str) -> str:
    (info,) = fns(src).values()
    return info.fingerprint


ORIGINAL = """
    def total(items, rate):
        '''Sum the items and apply the rate.'''
        result = 0
        for item in items:
            if item.price > 0:
                result += item.price * rate
        return result
"""


def test_functions_methods_and_nested_class_methods_are_listed_and_closures_are_not():
    found = fns("""
        def top():
            def inner(): return 1
            return inner
        class A:
            def m(self): return 1
            class B:
                def n(self): return 2
        async def run(): return 3
        if True:
            def conditional(): return 4
        """)
    assert sorted(found) == ["A.B.n", "A.m", "conditional", "run", "top"]


@pytest.mark.parametrize(
    "variant",
    [
        # renamed parameters and locals
        """
        def total(things, r):
            acc = 0
            for thing in things:
                if thing.price > 0:
                    acc += thing.price * r
            return acc
        """,
        # a different docstring, comments and formatting
        """
        def total( items,rate ):
            '''Another description entirely.'''
            # a comment
            result=0
            for item in items :
                if item.price>0 :
                    result+=item.price*rate     # trailing comment
            return result
        """,
        # a different function name and added annotations
        """
        def sum_it(items: list, rate: float) -> float:
            result = 0
            for item in items:
                if item.price > 0:
                    result += item.price * rate
            return result
        """,
        # no docstring at all
        """
        def total(items, rate):
            result = 0
            for item in items:
                if item.price > 0:
                    result += item.price * rate
            return result
        """,
    ],
)
def test_a_copy_with_renamed_locals_docstring_comments_or_layout_matches(variant):
    assert fp(variant) == fp(ORIGINAL)


@pytest.mark.parametrize(
    "variant",
    [
        ORIGINAL.replace("item.price * rate", "item.price - rate"),  # a changed operation
        ORIGINAL.replace("item.price > 0", "item.price >= 0"),  # a changed comparison
        ORIGINAL.replace("result = 0", "result = 1"),  # a changed constant
        ORIGINAL.replace("item.price * rate", "item.cost * rate"),  # a different attribute
        ORIGINAL.replace(
            "result += item.price * rate", "result = item.price * rate"
        ),  # a different statement
        ORIGINAL.replace(
            "for item in items:", "for item in reversed(items):"
        ),  # a different called function
        ORIGINAL.replace("def total", "@cached\n    def total"),  # a decorator
    ],
)
def test_a_copy_with_a_changed_operation_or_value_does_not_match(variant):
    assert fp(variant) != fp(ORIGINAL)


def test_an_attribute_that_shares_a_parameters_name_is_not_renamed_with_it():
    assert fp("def f(a): return a.x") == fp("def f(x): return x.x")
    assert fp("def f(a): return a.b") != fp("def f(a): return a.c")


def test_a_global_name_is_not_a_local():
    assert fp("def f(a): return helper(a)") != fp("def f(a): return other(a)")


def test_swapping_two_parameters_that_the_body_uses_differently_changes_the_fingerprint():
    assert fp("def f(a, b): return a - b") != fp("def f(a, b): return b - a")


def test_similarity_is_one_for_the_same_structure_and_low_for_unrelated_code():
    a = next(iter(fns(ORIGINAL).values()))
    b = next(iter(fns(ORIGINAL.replace("total", "other")).values()))
    unrelated = next(iter(fns("""
                def parse(text):
                    parts = text.split(',')
                    return {p.strip(): len(p) for p in parts if p}
                """).values()))
    near = next(
        iter(fns(ORIGINAL.replace("return result", "log(result)\n        return result")).values())
    )
    assert similarity(a, b) == 1.0
    assert similarity(a, unrelated) < 0.4
    assert similarity(a, unrelated) + 0.2 < similarity(a, near) < 1.0


def _map(**files: str):
    return {path: extract_functions(dedent(src), path) for path, src in files.items()}


def test_new_changed_removed_functions_are_listed_including_a_body_only_change():
    before = _map(**{"a.py": "def keep(): return 1\ndef edit(x): return x\ndef gone(): return 0\n"})
    after = _map(
        **{"a.py": "def keep(): return 1\ndef edit(x): return x + 1\ndef fresh(): return 9\n"}
    )
    changes = diff_functions(before, after)
    assert [c.after.qualname for c in changes.changed] == ["edit"] and not changes.changed[
        0
    ].docs_only
    assert [f.qualname for f in changes.added] == ["fresh"]
    assert [f.qualname for f in changes.removed] == ["gone"]
    assert changes.renamed == []


def test_a_rename_is_one_rename_not_an_add_and_a_removal():
    before = _map(**{"a.py": "def old_name(x):\n    return [i * 2 for i in x if i]\n"})
    after = _map(**{"a.py": "def new_name(values):\n    return [v * 2 for v in values if v]\n"})
    changes = diff_functions(before, after)
    assert [(r.before.qualname, r.after.qualname) for r in changes.renamed] == [
        ("old_name", "new_name")
    ]
    assert changes.added == [] and changes.removed == []


def test_a_method_rename_and_a_move_to_another_file_are_renames():
    before = _map(
        **{
            "a.py": "class A:\n    def m(self, x):\n        return x * 3 + 1\n",
            "c.py": "def mover(y):\n    return y * 5 + 2\n",
        }
    )
    after = _map(
        **{
            "a.py": "class A:\n    def renamed(self, v):\n        return v * 3 + 1\n",
            "b.py": "def helper(z):\n    return z * 5 + 2\n",
            "c.py": "",
        }
    )
    changes = diff_functions(before, after)
    pairs = {
        (r.before.path, r.before.qualname, r.after.path, r.after.qualname) for r in changes.renamed
    }
    assert pairs == {("a.py", "A.m", "a.py", "A.renamed"), ("c.py", "mover", "b.py", "helper")}
    assert changes.added == [] and changes.removed == []


def test_a_docstring_only_change_is_marked_as_one():
    before = _map(**{"a.py": "def f(x):\n    '''one'''\n    return x\n"})
    after = _map(**{"a.py": "def f(x):\n    '''two'''\n    return x\n"})
    (changed,) = diff_functions(before, after).changed
    assert changed.docs_only is True


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _workspace(tmp_path: Path, files: dict[str, str]):
    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q", "-b", "main")
    for name, text in files.items():
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        (target / name).write_text(dedent(text), encoding="utf-8")
    _git(target, "add", "-A")
    _git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    return create_run_workspace(target, tmp_path / "runs", "r1", target_branch="main")


def test_the_run_diff_lists_function_changes_from_the_real_before_and_after(tmp_path):
    ws = _workspace(
        tmp_path,
        {"app.py": "def add(a, b):\n    return a - b\n\ndef unused():\n    return 1\n"},
    )
    (ws.path / "app.py").write_text(
        "def add(a, b):\n    return a + b\n\ndef extra():\n    return 2\n", encoding="utf-8"
    )
    changes = analyze_capture(ws, capture(ws))
    assert [c.after.qualname for c in changes.changed] == ["add"]
    assert [f.qualname for f in changes.added] == ["extra"]
    assert [f.qualname for f in changes.removed] == ["unused"]
    assert changes.verified


def test_a_changed_file_in_another_language_makes_the_analysis_unverified_and_names_the_file(
    tmp_path, monkeypatch
):
    # With a ds-rs binary reachable (DS_RS_BIN or PATH) the .ts file is analysed natively and is
    # no longer "unsupported"; this test is about the Python-only analysis, so there is none.
    monkeypatch.delenv("DS_RS_BIN", raising=False)
    monkeypatch.setattr("core.verified_runs.native.shutil.which", lambda *_a, **_k: None)
    ws = _workspace(
        tmp_path, {"app.py": "def f():\n    return 1\n", "ui.ts": "export const a = 1;\n"}
    )
    (ws.path / "ui.ts").write_text("export const a = 2;\n", encoding="utf-8")
    (ws.path / "notes.md").write_text("changed\n", encoding="utf-8")
    changes = analyze_capture(ws, capture(ws))
    assert changes.unsupported == ["notes.md", "ui.ts"] or sorted(changes.unsupported) == [
        "notes.md",
        "ui.ts",
    ]
    assert changes.verified is False
    assert review_claims([], changes).analysis_status == "UNVERIFIED"


def test_a_python_file_that_no_longer_parses_is_unverified_and_its_functions_are_not_reported_removed(
    tmp_path,
):
    ws = _workspace(tmp_path, {"app.py": "def f():\n    return 1\n"})
    (ws.path / "app.py").write_text("def f(:\n", encoding="utf-8")
    changes = analyze_capture(ws, capture(ws))
    assert changes.unparsable == ["app.py"] and changes.removed == [] and not changes.verified


def test_a_claimed_change_not_in_the_diff_and_an_unclaimed_change_are_each_named(tmp_path):
    ws = _workspace(tmp_path, {"app.py": "def a():\n    return 1\n\ndef b():\n    return 1\n"})
    (ws.path / "app.py").write_text(
        "def a():\n    return 2\n\ndef b():\n    return 1\n", encoding="utf-8"
    )
    changes = analyze_capture(ws, capture(ws))
    review = review_claims([{"function": "app.py::b", "kind": "changed"}], changes)
    assert review.claimed_not_in_diff == ("app.py::b",)
    assert review.changed_not_claimed == ("app.py::a",)
    assert review.analysis_status == "ANALYSED"


def test_a_tested_claim_is_a_claim_until_a_check_that_ran_covers_it(tmp_path):
    ws = _workspace(tmp_path, {"app.py": "def a():\n    return 1\n"})
    (ws.path / "app.py").write_text("def a():\n    return 2\n", encoding="utf-8")
    changes = analyze_capture(ws, capture(ws))
    claim = {"function": "app.py::a", "kind": "tested"}
    only = review_claims([claim], changes).tested_claims
    assert only == (("app.py::a", "claim_only"),)
    with_check = review_claims(
        [{**claim, "check_id": "c1"}], changes, {"c1": "app.py::a"}
    ).tested_claims
    assert with_check == (("app.py::a", "covered_by_check"),)
    wrong_target = review_claims(
        [{**claim, "check_id": "c1"}], changes, {"c1": "app.py::other"}
    ).tested_claims
    assert wrong_target == (("app.py::a", "claim_only"),)
    unknown_check = review_claims(
        [{**claim, "check_id": "nope"}], changes, {"c1": "app.py::a"}
    ).tested_claims
    assert unknown_check == (("app.py::a", "claim_only"),)
