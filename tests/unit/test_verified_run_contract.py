"""Behavior contracts, the verification plan, mutation of mapped tests and generated property tests (work order 31e0eacd).

Each test builds its own git repository in a temporary folder; the property and mutation tests run real pytest
subprocesses against that folder.
"""

from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

from core.verified_runs.contract import (
    Behavior,
    Contract,
    PlanCheck,
    Property,
    PropertyRejected,
    check_contracts,
    find_test,
    generate_property_test,
    has_assertion,
    parse_contracts,
)
from core.verified_runs.isolation import capture, create_run_workspace
from core.verified_runs.mutation import (
    generate_mutants,
    measure_effectiveness,
    tests_that_pass_without_the_change,
)
from core.verified_runs.property_checks import run_properties
from core.verified_runs.pyfunctions import analyze_capture, extract_functions
from core.verified_runs.session import _unproven_test_gaps
from core.verified_runs.verdict import gate_checks, gate_contracts, gate_effectiveness


@pytest.fixture(autouse=True)
def _no_machine_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return done.stdout.strip()


def _workspace(tmp_path: Path, files: dict[str, str]):
    target = tmp_path / "target"
    target.mkdir(parents=True)
    _git(target, "init", "-q", "-b", "main")
    (target / "seed.txt").write_text("seed\n", encoding="utf-8")
    for name, text in files.items():
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        (target / name).write_bytes(dedent(text).encode("utf-8"))
    _git(target, "add", "-A")
    _git(target, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    return create_run_workspace(target, tmp_path / "runs", "r1", target_branch="main")


ADD = "def add(a, b):\n    return a + b\n"
BUGGY = "def add(a, b):\n    return a - b\n"
GOOD_TEST = "from app import add\n\ndef test_add_sums():\n    assert add(1, 2) == 3\n    assert add(0, 0) == 0\n"
NO_ASSERT = "from app import add\n\ndef test_add_runs():\n    add(1, 2)\n"
VACUOUS = "from app import add\n\ndef test_add_vacuous():\n    add(1, 2)\n    assert True\n"


def _contract(**override):
    base = dict(
        function="app.py::add",
        summary="add returns the arithmetic sum of its two arguments",
        behaviors=(Behavior("b1", "returns a + b for integers", ("test_app.py::test_add_sums",)),),
        properties=(),
        plan=(PlanCheck("test_app.py::test_add_sums", ("b1",), "hand-computed sums"),),
    )
    base.update(override)
    return Contract(**base)


def _changes(tmp_path: Path, before: str, after: str, tests: str = GOOD_TEST):
    ws = _workspace(tmp_path, {"app.py": before})
    (ws.path / "app.py").write_bytes(after.encode())
    (ws.path / "test_app.py").write_bytes(tests.encode())
    cap = capture(ws)
    return ws, cap, analyze_capture(ws, cap)


def _reader(ws, cap):
    def read(path: str):
        done = subprocess.run(
            ["git", "show", f"{cap.commit}:{path}"],
            cwd=ws.path,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return done.stdout if done.returncode == 0 else None

    return read


def _report(tmp_path, contracts, before=BUGGY, after=ADD, tests=GOOD_TEST):
    ws, cap, changes = _changes(tmp_path, before, after, tests)
    return check_contracts(changes, contracts, _reader(ws, cap))


# ---- contract and plan --------------------------------------------------------------------------------------------


def test_a_complete_contract_with_mapped_tests_and_a_plan_has_no_gaps(tmp_path):
    report = _report(tmp_path, {"app.py::add": _contract()})
    assert report.satisfied and report.checked == ["app.py::add"]


def test_a_changed_function_with_no_contract_is_a_gap_naming_it(tmp_path):
    report = _report(tmp_path, {})
    assert [str(g) for g in report.gaps] == [
        "app.py::add [contract]: no behavior contract for this new or changed function"
    ]


def test_a_docstring_only_change_and_an_unchanged_function_need_no_contract(tmp_path):
    ws = _workspace(
        tmp_path,
        {
            "app.py": "def add(a, b):\n    '''one'''\n    return a + b\n\ndef other():\n    return 1\n"
        },
    )
    (ws.path / "app.py").write_text(
        "def add(a, b):\n    '''two'''\n    return a + b\n\ndef other():\n    return 1\n",
        encoding="utf-8",
    )
    cap = capture(ws)
    assert check_contracts(analyze_capture(ws, cap), {}, _reader(ws, cap)).satisfied


@pytest.mark.parametrize(
    "summary, fragment",
    [("", "too short"), ("adds", "too short"), ("x" * 401, "concise")],
)
def test_the_summary_must_be_present_and_concise(tmp_path, summary, fragment):
    report = _report(tmp_path, {"app.py::add": _contract(summary=summary)})
    assert any(fragment in g.reason for g in report.gaps)


def test_a_behavior_with_no_test_names_the_function_and_the_behavior(tmp_path):
    contract = _contract(
        behaviors=(Behavior("b1", "returns a + b for integers", ()),),
        plan=(PlanCheck("t", ("b1",), "o"),),
    )
    report = _report(tmp_path, {"app.py::add": contract})
    assert "app.py::add [b1]: this behavior maps to no test" in [str(g) for g in report.gaps]


@pytest.mark.parametrize(
    "test_id, fragment",
    [
        ("test_app.py::test_missing", "no such test"),
        ("nofile.py::test_add_sums", "not in the captured tree"),
        ("test_app.py", "not a test node id"),
        ("test_app.py::test_add_runs", "no assertion"),
    ],
)
def test_a_mapped_test_must_exist_in_the_captured_tree_and_assert(tmp_path, test_id, fragment):
    contract = _contract(behaviors=(Behavior("b1", "returns a + b for integers", (test_id,)),))
    report = _report(
        tmp_path, {"app.py::add": contract}, tests=GOOD_TEST + "\n" + NO_ASSERT.split("\n\n", 1)[1]
    )
    assert any(fragment in g.reason for g in report.gaps), [str(g) for g in report.gaps]


def test_a_missing_plan_leaves_the_check_unsatisfied(tmp_path):
    report = _report(tmp_path, {"app.py::add": _contract(plan=())})
    assert any(g.item == "plan" and "no verification plan" in g.reason for g in report.gaps)


def test_a_plan_must_name_an_oracle_cover_stated_items_and_leave_none_uncovered(tmp_path):
    contract = _contract(plan=(PlanCheck("test_app.py::test_add_sums", ("b9",), ""),))
    reasons = " | ".join(g.reason for g in _report(tmp_path, {"app.py::add": contract}).gaps)
    assert (
        "no oracle is named" in reasons
        and "covers b9, which the contract does not state" in reasons
    )
    assert "b1 is covered by no check in the plan" in reasons


def test_malformed_contract_data_is_reported_not_skipped():
    assert parse_contracts([])[1][0].reason == 'expected {"contracts": [...]}'
    found, gaps = parse_contracts(
        {"contracts": [{"function": "app.py::add", "behaviors": [{"id": "b1"}]}, {"nope": 1}]}
    )
    assert found == {} and len(gaps) == 2


def test_contracts_parse_from_json_data():
    found, gaps = parse_contracts(
        {
            "contracts": [
                {
                    "function": "app.py::add",
                    "summary": "add returns the arithmetic sum",
                    "behaviors": [
                        {
                            "id": "b1",
                            "text": "returns a + b",
                            "tests": ["test_app.py::test_add_sums"],
                        }
                    ],
                    "properties": [
                        {
                            "id": "p1",
                            "text": "commutative",
                            "params": {"a": "integers()"},
                            "expect": "a",
                        }
                    ],
                    "plan": {
                        "checks": [
                            {
                                "check": "test_app.py::test_add_sums",
                                "covers": ["b1"],
                                "oracle": "by hand",
                            }
                        ]
                    },
                }
            ]
        }
    )
    assert gaps == [] and found["app.py::add"].properties[0].kind == "equals"


def test_assertion_detection_counts_assert_raises_and_unittest_style_and_not_a_bare_call():
    def check(src):
        return has_assertion(find_test(dedent(src), "test_x"))

    assert check("def test_x():\n    assert 1\n")
    assert check(
        "import pytest\ndef test_x():\n    with pytest.raises(ValueError):\n        int('a')\n"
    )
    assert check("def test_x(self=None):\n    self.assertEqual(1, 1)\n")
    assert not check("def test_x():\n    int('1')\n")
    assert not check("from hypothesis import given\n@given(1)\ndef test_x(a):\n    int('1')\n")


# ---- a new test has to fail once the fix is removed ----------------------------------------------------------------


PASSES_EITHER = (
    "from app import add\n\n"
    "def test_add_returns_a_number():\n"
    "    assert isinstance(add(1, 2), int)\n"
)


def test_a_new_test_that_passes_without_the_fix_does_not_satisfy_the_contract(tmp_path):
    node = "test_app.py::test_add_returns_a_number"
    contract = _contract(
        behaviors=(Behavior("b1", "returns a + b for integers", (node,)),),
        plan=(PlanCheck(node, ("b1",), "the result is an int"),),
    )
    ws, cap, changes = _changes(tmp_path / "vacuous", BUGGY, ADD, tests=PASSES_EITHER)
    report = check_contracts(changes, {"app.py::add": contract}, _reader(ws, cap))
    assert report.satisfied
    report.gaps.extend(
        _unproven_test_gaps({"app.py::add": contract}, report, ws, "", isolated=False)
    )
    assert not report.satisfied
    assert report.gaps[0].item == node
    assert "does not prove the change" in report.gaps[0].reason

    both = _contract(
        behaviors=(
            Behavior(
                "b1",
                "returns a + b for integers",
                ("test_app.py::test_add_sums", node),
            ),
        ),
        plan=(
            PlanCheck("test_app.py::test_add_sums", ("b1",), "hand-computed sums"),
            PlanCheck(node, ("b1",), "the result is an int"),
        ),
    )
    mixed, mixed_cap, mixed_changes = _changes(
        tmp_path / "mixed", BUGGY, ADD, tests=GOOD_TEST + "\n" + PASSES_EITHER
    )
    mixed_report = check_contracts(mixed_changes, {"app.py::add": both}, _reader(mixed, mixed_cap))
    assert mixed_report.satisfied
    mixed_weak = tests_that_pass_without_the_change(
        mixed.path,
        mixed.base_commit,
        "app.py::add",
        ["test_app.py::test_add_sums", node],
    )
    assert [item[0] for item in mixed_weak] == [node]

    held = _workspace(tmp_path / "held", {"app.py": BUGGY, "test_app.py": PASSES_EITHER})
    (held.path / "app.py").write_bytes(ADD.encode())
    capture(held)
    assert (
        tests_that_pass_without_the_change(held.path, held.base_commit, "app.py::add", [node]) == []
    )


def test_a_new_module_whose_test_cannot_be_collected_without_it_still_counts(tmp_path):
    """Pytest 9 reports the missing module as exit 4, the same code as a usage error."""
    ws = _workspace(tmp_path, {})
    (ws.path / "app.py").write_bytes(ADD.encode())
    (ws.path / "test_app.py").write_bytes(GOOD_TEST.encode())
    capture(ws)
    assert (
        tests_that_pass_without_the_change(
            ws.path, ws.base_commit, "app.py::add", ["test_app.py::test_add_sums"]
        )
        == []
    )
    present = _workspace(tmp_path / "present", {"app.py": ADD, "test_app.py": GOOD_TEST})
    missing = tests_that_pass_without_the_change(
        present.path, present.base_commit, "app.py::add", ["test_app.py::test_missing"]
    )
    assert len(missing) == 1 and "not shown" in missing[0][1]


# ---- can the mapped tests fail --------------------------------------------------------------------------------------


def test_mutants_are_distinct_valid_python_spread_across_the_function():
    src = "def f(a, b):\n    if a > b and not b:\n        return a - b\n    total = 0\n    total += a * 2\n    return total\n"
    mutants = generate_mutants(src, "f", limit=50)
    assert len(mutants) >= 6 and len({m.source for m in mutants}) == len(mutants)
    for m in mutants:
        ast.parse(m.source)
        assert m.source != ast.unparse(ast.parse(src))
    assert len(generate_mutants(src, "f", limit=3)) == 3
    assert generate_mutants(src, "missing") == []


def test_mapped_tests_that_fail_on_a_broken_function_count(tmp_path):
    ws, _, _ = _changes(tmp_path, BUGGY, ADD)
    result = measure_effectiveness(ws.path, "app.py::add", ["test_app.py::test_add_sums"], limit=4)
    assert result.status == "effective" and result.killed >= 1


def test_a_test_that_passes_against_every_broken_version_does_not_count(tmp_path):
    ws, _, _ = _changes(tmp_path, BUGGY, ADD, tests=VACUOUS)
    result = measure_effectiveness(
        ws.path, "app.py::add", ["test_app.py::test_add_vacuous"], limit=4
    )
    assert (
        result.status == "ineffective"
        and result.killed == 0
        and "passed against all" in result.detail
    )


def test_mapped_tests_that_already_fail_are_reported_as_such_not_as_effective(tmp_path):
    ws, _, _ = _changes(tmp_path, ADD, BUGGY)
    result = measure_effectiveness(ws.path, "app.py::add", ["test_app.py::test_add_sums"], limit=4)
    assert result.status == "baseline_failed"


def test_a_function_with_nothing_to_change_has_no_such_evidence(tmp_path):
    ws, _, _ = _changes(
        tmp_path, ADD, "def noop():\n    pass\n", tests="def test_x():\n    assert True\n"
    )
    result = measure_effectiveness(ws.path, "app.py::noop", ["test_app.py::test_x"])
    assert result.status == "no_mutants"


def test_the_mutation_run_leaves_the_checked_tree_untouched(tmp_path):
    ws, _, _ = _changes(tmp_path, BUGGY, ADD)
    before = (ws.path / "app.py").read_bytes()
    measure_effectiveness(ws.path, "app.py::add", ["test_app.py::test_add_sums"], limit=3)
    assert (ws.path / "app.py").read_bytes() == before and _git(
        ws.path, "status", "--porcelain"
    ) == ""


# ---- generated property tests ---------------------------------------------------------------------------------------


def _prop(
    expect="b + a",
    kind="equals",
    params=None,
    pid="p1",
    text="addition does not depend on the order of its arguments",
):
    return Property(pid, text, kind, params or {"a": "integers()", "b": "integers()"}, expect)


def _target(src=ADD, name="add"):
    return extract_functions(src, "app.py")[name], src


def test_a_property_with_inputs_and_an_independent_expectation_becomes_a_hypothesis_test():
    info, src = _target()
    text = generate_property_test(_prop(), info, src)
    ast.parse(text)
    assert "@given(a=st.integers(), b=st.integers())" in text and "from app import add" in text
    assert "assert result == (b + a)" in text and "derandomize=True" in text
    assert "not a proof of correctness" in text


@pytest.mark.parametrize(
    "expect, fragment",
    [
        ("add(b, a)", "restates the implementation"),  # calls the function under test
        ("app.add(a, b)", "restates the implementation"),  # names the module
        ("a + b", "own return expression"),  # a copy of the implementation
        ("(a) + (b)", "own return expression"),  # the same, differently written
        ("__import__('os').getcwd()", "neither an input nor an allowed builtin"),
        ("(lambda: a)()", "not allowed"),
        ("a.__class__", "dunder"),
        ("mystery(a)", "neither an input nor an allowed builtin"),
        ("", "no oracle"),
        ("a +", "does not parse"),
    ],
)
def test_an_expectation_that_restates_the_implementation_or_is_unsafe_is_rejected(expect, fragment):
    info, src = _target()
    with pytest.raises(PropertyRejected, match=fragment):
        generate_property_test(_prop(expect=expect), info, src)


@pytest.mark.parametrize(
    "prop, fragment",
    [
        (_prop(params={"a": "builds(int)", "b": "integers()"}), "not in the allowed set"),
        (
            _prop(params={"a": "integers(max_value=__import__('os'))", "b": "integers()"}),
            "not in the allowed set",
        ),
        (_prop(params={"a": "integers(settings=1)", "b": "integers()"}), "not allowed"),
        (_prop(params={"a": "integers()"}), "exactly the inputs"),
        (_prop(kind="mostly"), "not one of"),
    ],
)
def test_strategies_outside_the_allow_list_and_mismatched_inputs_are_rejected(prop, fragment):
    info, src = _target()
    with pytest.raises(PropertyRejected, match=fragment):
        generate_property_test(prop, info, src)


def test_methods_are_not_given_generated_properties():
    info, src = _target("class A:\n    def m(self, a):\n        return a\n", "A.m")
    with pytest.raises(PropertyRejected, match="module-level"):
        generate_property_test(_prop(params={"self": "integers()", "a": "integers()"}), info, src)


def test_an_invariant_property_may_use_the_result():
    src = "def order(xs):\n    return sorted(xs)\n"
    info, _ = _target(src, "order")
    text = generate_property_test(
        Property(
            "p1",
            "the result is sorted",
            "holds",
            {"xs": "lists(integers())"},
            "all(result[i] <= result[i + 1] for i in range(len(result) - 1))",
        ),
        info,
        src,
    )
    assert "result = order(xs)" in text and "assert (all(" in text


def test_a_property_test_fails_a_buggy_function_and_passes_the_correct_one(tmp_path):
    for source, expected in ((BUGGY, False), (ADD, True)):
        ws, cap, _ = _changes(tmp_path / ("good" if expected else "bad"), ADD, source)
        run = run_properties(ws.path, cap.tree_hash, _contract(properties=(_prop(),)))
        assert run.gaps == [] and len(run.checks) == 1
        check = run.checks[0]
        assert check["passed"] is expected, check["output_tail"]
        assert check["kind"] == "generated_property" and check["tree_hash"] == cap.tree_hash
        assert (
            _git(ws.path, "status", "--porcelain") == ""
        )  # the generated test never entered the tree


def test_a_rejected_property_is_a_gap_and_runs_nothing(tmp_path):
    ws, cap, _ = _changes(tmp_path, BUGGY, ADD)
    run = run_properties(ws.path, cap.tree_hash, _contract(properties=(_prop(expect="add(b, a)"),)))
    assert run.checks == [] and "restates the implementation" in run.gaps[0].reason


def test_without_hypothesis_the_property_is_a_gap_not_a_pass(tmp_path, monkeypatch):
    import core.verified_runs.property_checks as module

    monkeypatch.setattr(module, "hypothesis_available", lambda: False)
    ws, cap, _ = _changes(tmp_path, BUGGY, ADD)
    run = run_properties(ws.path, cap.tree_hash, _contract(properties=(_prop(),)))
    assert run.checks == [] and "hypothesis is not installed" in run.gaps[0].reason


def test_no_generated_text_or_report_claims_a_passing_generated_test_proves_correctness(tmp_path):
    ws, cap, _ = _changes(tmp_path, BUGGY, ADD)
    run = run_properties(ws.path, cap.tree_hash, _contract(properties=(_prop(),)))
    info, src = _target()
    texts = [
        generate_property_test(_prop(), info, src),
        run.checks[0]["evidence_for"],
        run.checks[0]["purpose"],
    ]
    for text in texts:
        cleaned = text.lower().replace("not a proof of correctness", "")
        for phrase in (
            "proves",
            "proof of correctness",
            "proven correct",
            "guarantees",
            "is correct",
        ):
            assert phrase not in cleaned, (phrase, text)
    assert (
        "evidence" in texts[0].lower() and "the property as stated" in run.checks[0]["evidence_for"]
    )


# ---- the gates -----------------------------------------------------------------------------------------------------


def test_contract_gaps_and_ineffective_tests_leave_the_run_unverified_and_name_them(tmp_path):
    report = _report(tmp_path, {})
    gate = gate_contracts(report)
    assert gate.state == "unverified" and gate.waivable and "app.py::add" in gate.detail
    assert gate_contracts(_report(tmp_path / "ok", {"app.py::add": _contract()})).state == "pass"
    assert gate_contracts(None).state == "unverified"


def test_the_effectiveness_gate_follows_what_the_mutation_run_showed():
    from core.verified_runs.mutation import Effectiveness

    assert gate_effectiveness([]).state == "pass"
    assert gate_effectiveness([Effectiveness("f", "effective", 2, 4)]).state == "pass"
    weak = gate_effectiveness(
        [Effectiveness("app.py::add", "ineffective", 0, 4, ["line 2: Add -> Sub"])]
    )
    assert weak.state == "unverified" and "app.py::add" in weak.detail
    assert gate_effectiveness([Effectiveness("f", "no_mutants")]).state == "unverified"
    assert gate_effectiveness([Effectiveness("f", "baseline_failed")]).state == "fail"


def test_a_buggy_function_is_rejected_by_the_contract_backed_property_and_test(tmp_path):
    """The demonstration: the agent's function is wrong, the contract says what right means, and the run does not pass."""
    from core.verified_runs.check_runner import pytest_argv, run_check
    from core.verified_runs.evidence import EvidenceStore, observe_capture, read_record

    ws, cap, changes = _changes(tmp_path, ADD, BUGGY)
    contract = _contract(
        properties=(_prop(),),
        plan=(
            PlanCheck("test_app.py::test_add_sums", ("b1",), "hand-computed sums"),
            PlanCheck("property:p1", ("p1",), "the same sum with the arguments swapped"),
        ),
    )
    assert check_contracts(
        changes, {"app.py::add": contract}, _reader(ws, cap)
    ).satisfied  # the paperwork is in order
    store = EvidenceStore(tmp_path / "ev" / "evidence.jsonl")
    store.append("capture", observe_capture(ws, cap))
    store.append(
        "check",
        run_check(
            ws.path,
            pytest_argv("test_app.py::test_add_sums"),
            "c1",
            cap.tree_hash,
            covers=["app.py::add"],
        ),
    )
    for prop_check in run_properties(ws.path, cap.tree_hash, contract).checks:
        store.append("check", prop_check)
    gate = gate_checks(read_record(store.path))
    assert gate.state == "fail" and "c1" in gate.detail and "property:app.py::add:p1" in gate.detail
