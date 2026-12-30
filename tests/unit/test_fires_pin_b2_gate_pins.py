"""Fires-tests for six `pin-tests` pins that hold a gate, a resolver or a manifest.

Each node plants the drift the pin exists to catch (a temporary copy of the pinned input
changed, or the pinned source patched to the drifted answer), calls the pin's OWN test
function, and requires it to FAIL naming the drift.

    pin:tests/unit/test_gate_manifests_name_real_files.py
    pin:tests/unit/test_pytest_node_resolver.py
    pin:tests/unit/test_pytest_collection_rules.py
    pin:tests/unit/test_pytest_collection_agreement.py
    pin:tests/unit/test_rule_enforcement_gate.py
    pin:tests/unit/test_no_scaffolded_stub_survives.py
"""

from __future__ import annotations

import functools
from pathlib import Path

import pytest
import yaml

from tests.helpers.resolver_cases import _CASES, _HELPER
from tests.helpers.resolver_cases import write_tree as _tree
from tests.unit import test_gate_manifests_name_real_files as manifest_pin
from tests.unit import test_no_scaffolded_stub_survives as stub_pin
from tests.unit import test_pytest_collection_agreement as agreement_pin
from tests.unit import test_pytest_collection_rules as rules_pin
from tests.unit import test_pytest_node_resolver as resolver_pin
from tests.unit import test_rule_enforcement_gate as gate_pin

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_a_manifest_gate_naming_a_deleted_test_file_fails_the_manifest_pin(tmp_path, monkeypatch):
    """Drift: a cull removed a test file and left a gate naming it. The pin is pointed at a copy
    of the manifest that still names it."""
    manifest = yaml.safe_load(manifest_pin.PRE_PUSH.read_text(encoding="utf-8"))
    next(g for g in manifest["gates"] if g["id"] == "pin-tests")["command"].append(
        "tests/unit/test_a_file_a_cull_deleted.py"
    )
    drifted = tmp_path / "pre-push.yaml"
    drifted.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    monkeypatch.setattr(manifest_pin, "PRE_PUSH", drifted)

    with pytest.raises(AssertionError, match=r"pin-tests: tests/unit/test_a_file_a_cull_deleted"):
        manifest_pin.test_pre_push_manifest_names_only_files_that_exist()


def test_a_resolver_that_accepts_a_helper_pytest_would_not_collect_fails_the_resolver_pin(
    tmp_path, monkeypatch
):
    """Drift: the function-name matcher stops applying ``python_functions``, so a helper named
    ``helper_x`` resolves although pytest never collects it (a rule enforced by nothing)."""
    from core.gates import pytest_node_resolver

    monkeypatch.setattr(pytest_node_resolver, "_name_matches", lambda patterns, name: True)
    root = _tree(
        tmp_path,
        {"pytest.ini": "[pytest]\n", "tests/helper.py": _HELPER, "tests/test_cases.py": _CASES},
    )

    with pytest.raises(AssertionError, match=r"^None\b"):
        resolver_pin.test_a_node_pytest_would_not_collect_is_refused_with_the_reason(
            root, "helper_x", "does not match python_functions"
        )


def test_a_default_exclusion_list_that_drifted_from_the_installed_pytest_fails_the_rules_pin(
    monkeypatch,
):
    """Drift: the hardcoded ``norecursedirs`` default loses ``build``, which the installed
    pytest still skips."""
    from core.gates import pytest_collection_rules

    monkeypatch.setattr(
        pytest_collection_rules,
        "DEFAULT_NORECURSEDIRS",
        tuple(d for d in pytest_collection_rules.DEFAULT_NORECURSEDIRS if d != "build"),
    )

    with pytest.raises(AssertionError, match=r"'build'"):
        rules_pin.test_the_default_norecursedirs_are_the_ones_the_installed_pytest_uses()


def test_a_resolver_that_refuses_a_directory_pytest_collects_fails_the_agreement_pin(
    tmp_path, monkeypatch
):
    """Drift: ``ok`` joins the default ``norecursedirs``, so the resolver refuses files that a
    real ``pytest --collect-only`` run (a subprocess) collects."""
    from core.gates import pytest_collection_rules

    monkeypatch.setattr(
        pytest_collection_rules,
        "DEFAULT_NORECURSEDIRS",
        (*pytest_collection_rules.DEFAULT_NORECURSEDIRS, "ok"),
    )

    with pytest.raises(AssertionError, match=r"a bare pytest run collects it, resolver says"):
        agreement_pin.test_the_resolver_agrees_with_a_directory_run_on_what_is_left_out(
            tmp_path, "defaults"
        )


def test_a_register_naming_a_test_that_does_not_exist_fails_the_rule_enforcement_pin(
    tmp_path, monkeypatch
):
    """Drift: a rule in a copy of the real register claims a node that was never written. The
    pin is pointed at that copy through its own ``audit`` binding."""
    register = yaml.safe_load((REPO_ROOT / "canonical" / "rules.yml").read_text(encoding="utf-8"))
    register["rules"][0]["enforced_by"] = [
        *register["rules"][0].get("enforced_by", []),
        "tests/unit/test_gone.py::test_a_rule_claims_this",
    ]
    drifted = tmp_path / "rules.yml"
    drifted.write_text(yaml.safe_dump(register, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(gate_pin, "audit", functools.partial(gate_pin.audit, drifted))

    with pytest.raises(AssertionError, match=r"test_gone\.py::test_a_rule_claims_this"):
        gate_pin.test_every_enforcement_claim_in_the_register_resolves()


def test_a_scaffolded_stub_left_in_the_tests_tree_fails_the_stub_pin(tmp_path, monkeypatch):
    """Drift: a stub written by the real scaffolder sits in the tree the pin scans, and the
    scaffolder's marker drifts away from the one the scan looks for."""
    from core.work_orders.task_scaffold import scaffold_failing_test

    scaffold_failing_test("tests/unit/test_planted_b2.py", title="A planted task", root=tmp_path)
    monkeypatch.setattr(stub_pin, "REPO_ROOT", tmp_path)
    with pytest.raises(AssertionError, match=r"unit/test_planted_b2\.py"):
        stub_pin.test_no_test_file_in_the_repository_holds_an_unreplaced_scaffold_stub()

    monkeypatch.setattr(stub_pin, "_UNREPLACED", "AN OLD MARKER: replace this body")
    with pytest.raises(AssertionError, match=r"unit/test_new_thing\.py"):
        stub_pin.test_the_scan_finds_a_real_scaffolded_stub(tmp_path / "other")
