"""Behavior contracts and the verification plan for new and changed Python functions (work order 31e0eacd).

A contract is a short statement of what a function must do, each behavior mapped to the test that covers it, and a plan
that names every check, what it covers and what decides pass or fail. ``check_contracts`` reports every gap with the
function and behavior named. It checks that the mapped tests exist in the captured tree and contain an assertion; whether
a test can fail at all is ``mutation.measure_effectiveness``. A new test is proof of this change only when it fails
with the implementation file restored to the recorded base (``mutation.passes_without_the_change``).

PROPERTIES. A property is generated into a Hypothesis test only when the contract supplies it, with typed inputs and an
expected value (``equals``: ``result == expect``) or an invariant (``holds``: ``expect`` is true with ``result`` bound).
The expectation is a restricted expression over the inputs. It is rejected, and no test is generated, when it:
  - names the function under test (or the module it lives in): that asserts the implementation against itself;
  - is the function's own return expression, parameters renamed: that asserts the implementation against a copy;
  - uses anything outside a small allow-list of operators and builtins.
A property test that passes is evidence for the property as stated, on the inputs Hypothesis generated. It is not a proof
and nothing in this package says it is.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.verified_runs.pyfunctions import OCCURRENCE, ChangeSet, FunctionInfo

MAX_SUMMARY = 400
MIN_SUMMARY = 15
MIN_BEHAVIOR_TEXT = 8

_STRATEGIES = {
    "integers": ("min_value", "max_value"),
    "floats": ("min_value", "max_value", "allow_nan", "allow_infinity"),
    "text": ("min_size", "max_size"),
    "booleans": (),
    "none": (),
    "just": (),
    "sampled_from": (),
    "lists": ("min_size", "max_size"),
    "tuples": (),
    "one_of": (),
}
_ORACLE_BUILTINS = frozenset(
    "sorted sum len abs min max reversed list set tuple any all round str int float bool range enumerate zip dict isinstance".split()
)
# Methods of the plain value types an expectation computes with. An attribute outside this set is refused: the
# generated expectation may not reach a frame, a global, a code object or a module through ``gi_frame``,
# ``f_globals`` and the like, which a "does not start with an underscore" rule lets through.
_ORACLE_ATTRS = frozenset(
    name
    for kind in (str, bytes, list, tuple, dict, set, frozenset, int, float, complex)
    for name in dir(kind)
    if not name.startswith("_") and name not in ("format", "format_map")
)
_ORACLE_NODES = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.BoolOp,
    ast.Compare,
    ast.IfExp,
    ast.Subscript,
    ast.Slice,
    ast.Tuple,
    ast.List,
    ast.Set,
    ast.Dict,
    ast.ListComp,
    ast.SetComp,
    ast.GeneratorExp,
    ast.DictComp,
    ast.comprehension,
    ast.Call,
    ast.Attribute,
    ast.Name,
    ast.Constant,
    ast.keyword,
    ast.Load,
    ast.Store,
    ast.operator,
    ast.unaryop,
    ast.boolop,
    ast.cmpop,
)


@dataclass(frozen=True)
class Behavior:
    id: str
    text: str
    tests: tuple[str, ...]


@dataclass(frozen=True)
class Property:
    id: str
    text: str
    kind: str  # equals | holds
    params: dict[str, str]
    expect: str


@dataclass(frozen=True)
class PlanCheck:
    check: str  # a test node id, or "property:<id>"
    covers: tuple[str, ...]
    oracle: str  # what decides pass or fail for this check


@dataclass(frozen=True)
class Contract:
    function: str  # "path::qualname"
    summary: str
    behaviors: tuple[Behavior, ...]
    properties: tuple[Property, ...] = ()
    plan: tuple[PlanCheck, ...] = ()


@dataclass(frozen=True)
class Gap:
    function: str
    item: str  # behavior id, property id, "contract", "plan" or a test id
    reason: str

    def __str__(self) -> str:
        return f"{self.function} [{self.item}]: {self.reason}"


@dataclass
class ContractReport:
    gaps: list[Gap] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)

    @property
    def satisfied(self) -> bool:
        return not self.gaps


def parse_contracts(data: Any) -> tuple[dict[str, Contract], list[Gap]]:
    """Read contracts from decoded JSON. A malformed entry is a gap, not an exception, and not silently skipped."""
    found: dict[str, Contract] = {}
    gaps: list[Gap] = []
    items = data.get("contracts") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return found, [Gap("(contracts)", "contracts", 'expected {"contracts": [...]}')]
    for raw in items:
        name = raw.get("function") if isinstance(raw, dict) else None
        if not isinstance(name, str) or "::" not in name:
            gaps.append(Gap(str(name), "contract", 'a contract needs "function": "path::qualname"'))
            continue
        try:
            behaviors = tuple(
                Behavior(str(b["id"]), str(b["text"]), tuple(str(t) for t in b.get("tests", [])))
                for b in raw.get("behaviors", [])
            )
            properties = tuple(
                Property(
                    str(p["id"]),
                    str(p["text"]),
                    str(p.get("kind", "equals")),
                    dict(p.get("params", {})),
                    str(p["expect"]),
                )
                for p in raw.get("properties", [])
            )
            plan_raw = raw.get("plan") or {}
            plan = tuple(
                PlanCheck(
                    str(c["check"]),
                    tuple(str(x) for x in c.get("covers", [])),
                    str(c.get("oracle", "")),
                )
                for c in plan_raw.get("checks", [])
            )
        except (KeyError, TypeError, AttributeError) as exc:
            gaps.append(Gap(name, "contract", f"malformed: {type(exc).__name__} {exc}"))
            continue
        found[name] = Contract(name, str(raw.get("summary", "")), behaviors, properties, plan)
    return found, gaps


def load_contracts_file(path: Path) -> tuple[dict[str, Contract], list[Gap]]:
    try:
        return parse_contracts(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        return {}, [Gap("(contracts)", "contracts", f"could not be read: {exc}")]


# ---- tests mapped to behaviors -----------------------------------------------------------------------------------


def _is_assertion(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return True
    if isinstance(node, ast.With):
        return any(
            isinstance(i.context_expr, ast.Call)
            and _call_name(i.context_expr) in ("raises", "warns", "assertRaises", "assertWarns")
            for i in node.items
        )
    if isinstance(node, ast.Call):
        name = _call_name(node)
        return name.startswith("assert") or name in ("fail", "raises")
    return False


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def _test_name_parts(name: str) -> list[str]:
    """``['Class', 'test']`` for ``Class::test``, ``Class.test`` and ``Class::test[param]``: pytest writes the first and
    the parameter, a contract may write the second, and neither is a function name until it is split.
    """
    return [part for part in re.split(r"::|\.", name.split("[", 1)[0]) if part]


def pytest_node_id(test_id: str) -> str:
    """``test_id`` as pytest takes it: ``path::Class::test``. A contract's ``path::Class.test`` is not a node id."""
    path, sep, name = test_id.partition("::")
    if not sep:
        return test_id
    head, bracket, rest = name.partition("[")
    return f"{path}::{'::'.join(_test_name_parts(head))}{bracket}{rest}"


def find_test(source: str, test_name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """The test function (or method, as ``Class::name`` or ``Class.name``) in ``source``."""
    tree = ast.parse(source)
    parts = _test_name_parts(test_name)
    if not parts:
        return None
    scope: list[ast.stmt] = tree.body
    for part in parts[:-1]:
        scope = next((n.body for n in scope if isinstance(n, ast.ClassDef) and n.name == part), [])
    return next(
        (
            n
            for n in scope
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == parts[-1]
        ),
        None,
    )


def has_assertion(test: ast.AST) -> bool:
    return any(_is_assertion(n) for n in ast.walk(test))


def is_test_file(path: str) -> bool:
    """A file of tests: under a tests folder, or named test_*.py, *_test.py or conftest.py."""
    parts = path.replace("\\", "/").split("/")
    name = parts[-1]
    return (
        any(p in ("tests", "test") for p in parts[:-1])
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
    )


def check_contracts(
    changes: ChangeSet,
    contracts: dict[str, Contract],
    read_file,  # callable(path) -> str | None: the file as it is in the captured tree
) -> ContractReport:
    """Every new or behavior-changed function needs a contract, its behaviors mapped to real tests that assert, and a plan."""
    report = ContractReport()
    subjects: list[FunctionInfo] = [
        *changes.added,
        *[c.after for c in changes.changed if not c.docs_only],
    ]
    # Tests are what a contract points at; they are not asked for a contract of their own.
    for info in [i for i in subjects if not is_test_file(i.path)]:
        key = f"{info.path}::{info.qualname}"
        report.checked.append(key)
        contract = contracts.get(key)
        if contract is None:
            report.gaps.append(
                Gap(key, "contract", "no behavior contract for this new or changed function")
            )
            continue
        _check_one(report, contract, read_file)
    return report


def _check_one(report: ContractReport, contract: Contract, read_file) -> None:
    key = contract.function
    size = len(contract.summary.strip())
    if size < MIN_SUMMARY:
        report.gaps.append(
            Gap(
                key,
                "contract",
                "the summary is missing or too short to say what the function must do",
            )
        )
    elif size > MAX_SUMMARY:
        report.gaps.append(
            Gap(
                key,
                "contract",
                f"the summary is {size} characters; a contract is concise (at most {MAX_SUMMARY})",
            )
        )
    if not contract.behaviors:
        report.gaps.append(Gap(key, "contract", "no behavior is stated"))
    ids = {b.id for b in contract.behaviors} | {p.id for p in contract.properties}
    for behavior in contract.behaviors:
        if len(behavior.text.strip()) < MIN_BEHAVIOR_TEXT:
            report.gaps.append(Gap(key, behavior.id, "the behavior is not stated"))
        if not behavior.tests:
            report.gaps.append(Gap(key, behavior.id, "this behavior maps to no test"))
        for test_id in behavior.tests:
            problem = _test_problem(test_id, read_file)
            if problem:
                report.gaps.append(Gap(key, behavior.id, f"{test_id}: {problem}"))
    if not contract.plan:
        report.gaps.append(
            Gap(
                key,
                "plan",
                "no verification plan: it must name the checks, what each covers and its oracle",
            )
        )
        return
    covered: set[str] = set()
    for check in contract.plan:
        covered.update(check.covers)
        if not check.oracle.strip():
            report.gaps.append(Gap(key, "plan", f"{check.check}: no oracle is named"))
        for ref in check.covers:
            if ref not in ids:
                report.gaps.append(
                    Gap(
                        key,
                        "plan",
                        f"{check.check} covers {ref}, which the contract does not state",
                    )
                )
    for item in sorted(ids - covered):
        report.gaps.append(Gap(key, "plan", f"{item} is covered by no check in the plan"))


def _test_problem(test_id: str, read_file) -> str | None:
    path, _, name = test_id.partition("::")
    if not name:
        return "not a test node id (expected path::test_name)"
    source = read_file(path)
    if source is None:
        return "the file is not in the captured tree"
    try:
        test = find_test(source, name)
    except SyntaxError:
        return "the file does not parse"
    if test is None:
        return "no such test in the captured tree"
    if not has_assertion(test):
        return "the test has no assertion, so it cannot fail and does not count"
    return None


# ---- properties: validation and generation ----------------------------------------------------------------------


class PropertyRejected(Exception):
    """A property was not turned into a test, with the reason."""


def _strategy_source(node: ast.AST) -> str:
    if isinstance(node, ast.Constant):
        return repr(node.value)
    if isinstance(node, (ast.List, ast.Tuple)) and all(
        isinstance(e, ast.Constant) for e in node.elts
    ):
        return ast.unparse(node)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _STRATEGIES
    ):
        allowed = _STRATEGIES[node.func.id]
        args = [_strategy_source(a) for a in node.args]
        for kw in node.keywords:
            if kw.arg not in allowed:
                raise PropertyRejected(f"strategy argument {kw.arg!r} is not allowed")
            args.append(f"{kw.arg}={_strategy_source(kw.value)}")
        return f"st.{node.func.id}({', '.join(args)})"
    raise PropertyRejected(
        f"strategy {ast.unparse(node)!r} is not in the allowed set: {', '.join(sorted(_STRATEGIES))}"
    )


def strategy_to_source(text: str) -> str:
    try:
        return _strategy_source(ast.parse(text, mode="eval").body)
    except SyntaxError as exc:
        raise PropertyRejected(f"strategy {text!r} does not parse: {exc.msg}") from exc


def _expected_expression(
    prop: Property, params: list[str], forbidden: set[str], fn_node: ast.FunctionDef | None
) -> ast.Expression:
    try:
        tree = ast.parse(prop.expect, mode="eval")
    except SyntaxError as exc:
        raise PropertyRejected(f"the expectation does not parse: {exc.msg}") from exc
    allowed_names = set(params) | _ORACLE_BUILTINS | ({"result"} if prop.kind == "holds" else set())
    # Names a comprehension binds inside the expression are its own, not inputs.
    allowed_names |= {
        n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
    }
    for node in ast.walk(tree):
        if not isinstance(node, _ORACLE_NODES):
            raise PropertyRejected(
                f"the expectation uses {type(node).__name__}, which is not allowed"
            )
        if isinstance(node, ast.Name) and node.id in forbidden:
            raise PropertyRejected(
                f"the expectation names {node.id!r}, the function under test or its module: that restates the implementation"
            )
        if isinstance(node, ast.Name) and node.id not in allowed_names:
            raise PropertyRejected(
                f"the expectation uses the name {node.id!r}, which is neither an input nor an allowed builtin"
            )
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise PropertyRejected("the expectation reaches a private or dunder attribute")
    # After the loop, so a name the expectation should not use is reported as that, not as the attribute on it.
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr not in _ORACLE_ATTRS:
            raise PropertyRejected(
                f"the expectation uses the attribute {node.attr!r}, which is not a method of a plain value type"
            )
    if (
        fn_node is not None
        and prop.kind == "equals"
        and _same_as_return(tree.body, fn_node, params)
    ):
        raise PropertyRejected(
            "the expectation is the function's own return expression: that restates the implementation"
        )
    return tree


def _positional(expr: ast.AST, params: list[str]) -> str:
    tree = ast.parse(ast.unparse(expr), mode="eval")
    mapping = {name: f"p{i}" for i, name in enumerate(params)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in mapping:
            node.id = mapping[node.id]
    return ast.dump(tree.body)


def _same_as_return(expected: ast.AST, fn_node: ast.FunctionDef, params: list[str]) -> bool:
    body = [
        s
        for s in fn_node.body
        if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
    ]
    returns = [s for s in body if isinstance(s, ast.Return) and s.value is not None]
    if len(body) != 1 or len(returns) != 1:
        return False
    fn_params = [
        a.arg for a in [*fn_node.args.posonlyargs, *fn_node.args.args, *fn_node.args.kwonlyargs]
    ]
    return _positional(returns[0].value, fn_params) == _positional(expected, params)


def module_of(path: str) -> str:
    return path[:-3].replace("\\", "/").replace("/", ".") if path.endswith(".py") else path


def generate_property_test(prop: Property, target: FunctionInfo, source: str) -> str:
    """The text of a Hypothesis test for ``prop`` of ``target``, or ``PropertyRejected`` with the reason."""
    if "." in target.qualname:
        raise PropertyRejected(
            "properties are generated for module-level functions; methods are not supported"
        )
    if OCCURRENCE in target.qualname:
        raise PropertyRejected(
            "the name is defined more than once in the module, so a property cannot say which definition it is about"
        )
    if prop.kind not in ("equals", "holds"):
        raise PropertyRejected(f"property kind {prop.kind!r} is not one of: equals, holds")
    if not prop.expect.strip():
        raise PropertyRejected(
            "the property supplies no expected value or invariant, so there is no oracle"
        )
    tree = ast.parse(source)
    fn_node = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == target.qualname), None
    )
    params = list(target.params)
    if set(prop.params) != set(params):
        raise PropertyRejected(
            f"the property must give a strategy for exactly the inputs {params}; it gives {sorted(prop.params)}"
        )
    module = module_of(target.path)
    forbidden = {target.qualname, *module.split(".")}
    expected = _expected_expression(prop, params, forbidden, fn_node)
    strategies = ", ".join(f"{name}={strategy_to_source(prop.params[name])}" for name in params)
    call = f"{target.qualname}({', '.join(params)})"
    check = (
        f"result == ({ast.unparse(expected.body)})"
        if prop.kind == "equals"
        else f"({ast.unparse(expected.body)})"
    )
    statement = " ".join(prop.text.split())
    return (
        "# Generated by Dream Studio from a behavior contract.\n"
        "# A pass is evidence for the property stated here, on the inputs generated. It is not a proof of correctness.\n"
        f"# Property {prop.id}: {statement}\n"
        "from hypothesis import given, settings, strategies as st\n\n"
        f"from {module} import {target.qualname}\n\n\n"
        "@settings(max_examples=100, deadline=None, derandomize=True, database=None)\n"
        f"@given({strategies})\n"
        f"def test_property_{prop.id}({', '.join(params)}):\n"
        f"    result = {call}\n"
        f"    assert {check}, (result, {', '.join(params)})\n"
    )
