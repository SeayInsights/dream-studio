"""Every guard names a test that plants a violation and sees it refused.

The failure this repository repeats is a correct check wired to nothing: a gate no push runs, a
rule whose enforcer was renamed, a detector that reports clean because its pattern never
matched. A guard counts only once a test has proved it fires.

THE GUARDS ARE DERIVED FROM THE CODE, never listed by hand (the families and the rules for
reading them are in `tests/helpers/guard_inventory.py`): every pre-push gate, every rule that
claims an enforcer, every `core/gates` module a manifest runs or that runs on its own, every
test file `pin-tests` runs, every workflow `run:` step, every pre-commit hook and every
`ci_gate` check. `canonical/policies/guard-fires-tests.yaml` maps each to the pytest node ids
of the tests that plant its violation. This module fails when a derived guard has no entry,
when an entry names no guard, and when a mapped node is not one a default pytest run collects
(resolved by running `pytest --collect-only`, never by reading the file as text). There is no
exemption list and no baseline: an entry has two keys, `guard` and `fires`. The one way to
leave a derived identity out is `NOT_DERIVED` below: every entry names a reason, a stale entry
fails, and a step or module that nobody classified fails.

WHAT THIS CANNOT CHECK is whether a mapped test really plants and refuses. A reviewer reads
that; the criterion per family is in the inventory's header. What it does check is every cheap
way a mapping goes false: the node is gone, renamed, parametrised away, marked install_check
(never collected by default), skipped or xfailed outright, named as the clean half of a pair,
in a file that never mentions the gate, not one of the rule's own `enforced_by` nodes, a test of
this very file, standing for two guards of one family, or in a file no push and no pr-smoke run
runs.

The checks are proved here against a small repository this module builds and breaks, one
defect at a time, so each way the checker can be satisfied by accident is a test that fails
when the check is removed.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.helpers import guard_inventory as gi

REPO_ROOT = Path(__file__).resolve().parents[2]
INVENTORY = REPO_ROOT / "canonical" / "policies" / "guard-fires-tests.yaml"
THIS_FILE = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()

#: Identities that are derived and are NOT guards, each with the reason. A gate, a rule or a pin
#: can never be listed here: those are the guards. A step that is a tool pass, an install, a
#: toolchain or an artifact decides nothing of its own; an advisory report cannot refuse; a check
#: that needs a network service has no hermetic plant. A new step or module that is not mapped
#: and not named here fails the gate test.
NOT_DERIVED: dict[str, str] = {
    "module:core.gates.deterministic_evidence": (
        "A report, not a verdict: main() is documented advisory and always returns 0, and its "
        "facts only feed the grader prompt and the close result, so nothing it does can refuse."
    ),
    "check:ci_gate:security": (
        "pip_audit needs a live vulnerability service and its verdict is the third-party tool's; "
        "no hermetic plant exists, and a failing path would only prove pip_audit works."
    ),
    "step:ci.yml:pr-smoke:Install dev dependencies": "Dependency install: setup with no decision.",
    "step:ci.yml:pr-smoke:Dependency vulnerability scan": (
        "continue-on-error: true, so it cannot fail the job; the blocking form is "
        "check:ci_gate:security."
    ),
    "step:kernel-spark.yml:spark:Point GNAT at the macOS SDK": (
        "Environment setup: writes SDKROOT to GITHUB_ENV and checks nothing."
    ),
    "step:kernel-spark.yml:spark:Platform and tool versions": (
        "Version print only (uname, gcc, gprbuild, gnatprove --version); it decides nothing."
    ),
    "step:kernel-spark.yml:spark:Build, replay, prove (build.sh all)": (
        "Needs the pinned multi-hundred-MB GNAT/GNATprove toolchain; the verdict is gnatprove's "
        "own, and the escape check on its inputs is the separate Reject prover escapes step."
    ),
    "step:kernel-spark.yml:spark:Rust toolchain": "Toolchain install (rustup) with no decision.",
    "step:kernel-spark.yml:spark:Format and lint": (
        "cargo fmt and clippy are the third-party tools' own verdict over a crate; their failing "
        "path is the exit status gate:rust-local's fires-tests drive."
    ),
    "step:kernel-spark.yml:spark:Default build (no Ada) and its tests": (
        "A cargo test pass over the workspace: cargo's own verdict."
    ),
    "step:kernel-spark.yml:spark:cargo test --features ada (the linked core)": (
        "cargo clippy and cargo test with the Ada feature, which needs the GNAT toolchain: "
        "cargo's own verdict."
    ),
    "step:kernel-spark.yml:spark:Threads without a lock, repeated": (
        "A loop of cargo test runs under set -e: cargo's own verdict."
    ),
    "step:kernel-spark.yml:spark:Binary sizes (stripped release)": (
        "Artifact build and size print for documentation; it asserts nothing."
    ),
    "step:release.yml:release:Install dependencies": "Dependency install: setup with no decision.",
    "step:release.yml:release:Apply release notes and semver version bump": (
        "Release publishing on workflow_dispatch: applies the changelog and bump and refuses "
        "nothing a push depends on."
    ),
    "step:release.yml:release:Open release PR": (
        "Release publishing: git push and gh pr create, no check."
    ),
    "step:rust.yml:ds-store:Install the Python package": (
        "Dependency install: setup with no decision."
    ),
    "step:rust.yml:ds-store:Toolchain": "Toolchain install (rustup) with no decision.",
    "step:rust.yml:ds-store:Fetch the locked dependencies": (
        "cargo fetch --locked is the tool's own verdict."
    ),
    "step:rust.yml:ds-store:Build the kernel crates frozen and offline": (
        "cargo build --locked --frozen --offline is cargo's own verdict; kernel_dependencies "
        "checks that this step stays in the workflow."
    ),
    "step:rust.yml:ds-store:Format": "cargo fmt --check is the third-party tool's own verdict.",
    "step:rust.yml:ds-store:Clippy": "cargo clippy is the third-party tool's own verdict.",
    "step:rust.yml:ds-store:Golden fixtures match the Python reference": (
        "Four cargo test passes: cargo's own verdict over the golden machinery."
    ),
    "step:rust.yml:ds-store:Release build": "Artifact build (cargo build --release).",
    "step:rust.yml:ds-store:Smoke test the release binary": (
        "A cargo test pass over the built binary: cargo's own verdict."
    ),
}


def _check(root: Path, inventory: Path, **kwargs) -> list[str]:
    kwargs.setdefault("self_file", THIS_FILE)
    return gi.problems_with(root, inventory, **kwargs)


# ---------------------------------------------------------------------------------------
# The real repository
# ---------------------------------------------------------------------------------------


def test_every_gate_and_rule_names_a_test_that_plants_its_violation():
    guards, derivation = gi.derive_guards(REPO_ROOT, not_derived=NOT_DERIVED, self_file=THIS_FILE)
    assert not derivation, derivation
    problems = _check(REPO_ROOT, INVENTORY, not_derived=NOT_DERIVED)
    assert not problems, (
        f"{len(problems)} guard(s) have no fires-test, or a mapped test that is not one:\n  "
        + "\n  ".join(problems)
    )
    assert any(
        root == REPO_ROOT for root, _ in gi._COLLECTED
    ), "no mapped file was collected by pytest, so the nodes were never resolved"


def test_no_guard_is_exempt():
    """No exemption list, no baseline, no guard counted by a smaller rule than the rest."""
    mapping, shape = gi.read_inventory(INVENTORY)
    assert not shape, shape
    document = yaml.safe_load(INVENTORY.read_text("utf-8"))
    assert set(document) <= {"name", "description", "version", "guards"}, (
        "the inventory grew a top-level key; an exemption or baseline list would live there: "
        f"{sorted(set(document))}"
    )
    for entry in document["guards"]:
        assert set(entry) == {
            "guard",
            "fires",
        }, f"{entry.get('guard')} carries keys beyond guard and fires: {sorted(entry)}"
    guards, derivation = gi.derive_guards(REPO_ROOT, not_derived=NOT_DERIVED, self_file=THIS_FILE)
    assert not derivation, derivation
    uncovered = [g for g in guards if not mapping.get(g)]
    assert not uncovered, f"guards with no fires-test: {uncovered}"
    assert sorted(mapping) == sorted(guards), "the inventory and the derived guards differ"

    # The only identities that may be left out of the count are not checks that decide anything.
    for identity, reason in NOT_DERIVED.items():
        assert identity.split(":", 1)[0] in {
            "step",
            "module",
            "check",
            "hook",
        }, f"{identity} is a gate, rule or pin; those are the guards and cannot be exempt"
        assert identity not in mapping, f"{identity} is both mapped and not_derived"
        assert len(reason.strip()) >= 20, identity

    register = yaml.safe_load((REPO_ROOT / "canonical/rules.yml").read_text("utf-8"))
    outside = [r for r in register["rules"] if not r.get("enforced_by")]
    assert outside, "no rule is outside the count; the classification this relies on is gone"
    for rule in outside:
        assert rule.get("guidance") is True or rule.get("unenforced"), (
            f"rule {rule['id']} claims no enforcer and is neither guidance nor declared "
            "unenforced, so it would be counted by nothing"
        )
        assert f"rule:{rule['id']}" not in mapping


def test_a_guard_with_no_fires_test_fails_the_gate(tmp_path):
    """Mutation check: take one mapping out of a copy and the gate names the guard it lost.

    One guard of each family, so every derivation is shown to be consulted.
    """
    base = yaml.safe_load(INVENTORY.read_text("utf-8"))["guards"]
    copy = tmp_path / "inventory.yaml"
    copy.write_text(yaml.safe_dump({"version": 1, "guards": base}), "utf-8")
    kwargs = {"not_derived": NOT_DERIVED, "resolve_nodes": False}
    assert _check(REPO_ROOT, copy, **kwargs) == []
    guards, _ = gi.derive_guards(REPO_ROOT, not_derived=NOT_DERIVED, self_file=THIS_FILE)
    for family in gi.FAMILIES:
        victim = next(g for g in guards if g.startswith(f"{family}:"))
        entries = [e for e in base if e["guard"] != victim]
        copy.write_text(yaml.safe_dump({"version": 1, "guards": entries}), "utf-8")
        assert _check(REPO_ROOT, copy, **kwargs) == [
            f"{victim}: no test is named that plants its violation and sees it refused"
        ], victim


# ---------------------------------------------------------------------------------------
# A small repository, broken one way at a time
# ---------------------------------------------------------------------------------------

_SELF = "tests/unit/test_self_gate.py"
_PLANT = "tests/test_alpha.py::test_alpha_rejects_a_planted_violation"
_PIN_PLANT = "tests/test_pin.py::test_pin_tests_refuses_a_drifted_pin"

_MINI = {
    "canonical/policies/pre-push.yaml": (
        "gates:\n"
        "  - id: alpha-gate\n    tier: blocking\n    command: [py, -m, core.gates.alpha, tests/test_other.py]\n"
        "  - id: pin-tests\n    tier: blocking\n"
        "    command: [py, -m, pytest, tests/test_alpha.py, tests/test_pin.py, -q]\n"
    ),
    "canonical/rules.yml": (
        "rules:\n"
        "  - id: r-one\n    statement: s\n    source: x\n"
        f"    enforced_by:\n      - {_PLANT}\n"
        "  - id: r-guide\n    statement: s\n    source: x\n    guidance: true\n"
        "    why: no check can settle a statement about the model\n"
    ),
    "core/gates/alpha.py": 'def main():\n    return 0\n\n\nif __name__ == "__main__":\n    main()\n',
    "core/gates/beta.py": "def main():\n    return 0\n",
    "tests/test_alpha.py": (
        "def test_alpha_rejects_a_planted_violation():\n    pass\n\n\n"
        "def test_alpha_second_plant():\n    pass\n"
    ),
    "tests/test_pin.py": "def test_pin_tests_refuses_a_drifted_pin():\n    pass\n",
    "tests/test_skipped.py": (
        "import pytest\n\n\n@pytest.mark.skip(reason='later')\ndef test_alpha_skipped_plant():\n"
        "    pass\n"
    ),
    "tests/test_marked.py": (
        "import pytest\n\n\n@pytest.mark.install_check\ndef test_alpha_machine_plant():\n    pass\n"
    ),
    "tests/test_broken.py": "import a_module_that_was_deleted\n\n\ndef test_alpha_broken_plant():\n    pass\n",
    "tests/test_other.py": "def test_something_else_entirely():\n    pass\n",
    "tests/test_controls.py": "def test_alpha_clean_tree_passes():\n    pass\n",
    _SELF: "def test_gate():\n    pass\n",
    "pytest.ini": "[pytest]\nmarkers =\n    install_check: machine check\n",
    ".github/workflows/ci.yml": (
        "jobs:\n  j:\n    steps:\n      - name: Run\n"
        "        run: python -m pytest tests/test_alpha.py tests/test_pin.py -q\n"
    ),
}

_MINI_FAMILIES = ("gate", "rule", "module", "pin", "step")

_BASE_MAP = {
    "gate:alpha-gate": [_PLANT],
    "gate:pin-tests": [_PIN_PLANT],
    "rule:r-one": [_PLANT],
    "module:core.gates.alpha": [_PLANT],
    "pin:tests/test_alpha.py": [_PLANT],
    "pin:tests/test_pin.py": [_PIN_PLANT],
    "step:ci.yml:j:Run": [_PLANT],
}


@pytest.fixture(scope="module")
def mini(tmp_path_factory):
    root = tmp_path_factory.mktemp("mini")
    for relative, text in _MINI.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


def _inventory(root: Path, mapping: dict, name: str = "inv.yaml") -> Path:
    path = root / name
    entries = [{"guard": g, "fires": list(n)} for g, n in mapping.items()]
    path.write_text(yaml.safe_dump({"version": 1, "guards": entries}), "utf-8")
    return path


def _mini_check(root: Path, mapping: dict, **kwargs) -> list[str]:
    kwargs.setdefault("self_file", _SELF)
    kwargs.setdefault("families", _MINI_FAMILIES)
    return gi.problems_with(root, _inventory(root, mapping), **kwargs)


def _with(changes: dict | None = None) -> dict:
    mapping = {g: list(n) for g, n in _BASE_MAP.items()}
    mapping.update(changes or {})
    return mapping


def test_the_small_repository_is_itself_clean(mini):
    assert _mini_check(mini, _BASE_MAP) == []


def test_a_mapped_node_marked_skip_or_install_check_or_broken_is_not_a_fires_test(mini):
    skipped = _mini_check(
        mini, _with({"gate:alpha-gate": ["tests/test_skipped.py::test_alpha_skipped_plant"]})
    )
    assert any(
        "test_alpha_skipped_plant is skipped or xfailed outright" in p for p in skipped
    ), skipped
    marked = _mini_check(
        mini, _with({"gate:alpha-gate": ["tests/test_marked.py::test_alpha_machine_plant"]})
    )
    assert any(
        "test_alpha_machine_plant is not collected by a default pytest run" in p for p in marked
    )
    broken = _mini_check(
        mini, _with({"gate:alpha-gate": ["tests/test_broken.py::test_alpha_broken_plant"]})
    )
    assert any(
        "test_alpha_broken_plant is not collected" in p and "ModuleNotFoundError" in p
        for p in broken
    ), broken


def test_a_mapped_node_that_does_not_exist_or_is_not_a_node_id_is_refused(mini):
    gone = _mini_check(mini, _with({"gate:alpha-gate": ["tests/test_alpha.py::test_was_renamed"]}))
    assert any(
        "alpha-gate: tests/test_alpha.py::test_was_renamed is not collected" in p for p in gone
    )
    junk = _mini_check(mini, _with({"gate:alpha-gate": ["alpha is covered, trust me"]}))
    assert any("is not a pytest node id" in p for p in junk), junk


def test_a_test_of_the_gate_itself_is_not_a_fires_test(mini):
    problems = _mini_check(mini, _with({"gate:alpha-gate": [f"{_SELF}::test_gate"]}))
    assert any("is a test of this gate, not of the guard" in p for p in problems), problems


def test_one_test_cannot_stand_for_two_guards_of_a_family(mini):
    problems = _mini_check(mini, _with({"gate:pin-tests": [_PLANT]}))
    assert any(
        p.startswith(f"{_PLANT}: stands for 2 guards of family 'gate'") for p in problems
    ), problems


def test_a_control_test_is_not_a_fires_test(mini):
    problems = _mini_check(
        mini, _with({"gate:alpha-gate": ["tests/test_controls.py::test_alpha_clean_tree_passes"]})
    )
    assert any("reads as the clean half of a pair" in p for p in problems), problems


def test_a_gate_or_module_test_must_be_in_a_file_that_names_it(mini):
    problems = _mini_check(
        mini, _with({"gate:alpha-gate": ["tests/test_other.py::test_something_else_entirely"]})
    )
    assert any(
        p.startswith("gate:alpha-gate: tests/test_other.py never mentions") for p in problems
    )
    problems = _mini_check(
        mini,
        _with({"module:core.gates.alpha": ["tests/test_other.py::test_something_else_entirely"]}),
    )
    assert any(
        p.startswith("module:core.gates.alpha: tests/test_other.py never mentions ['alpha']")
        for p in problems
    ), problems


def test_a_rule_may_only_name_its_own_enforcers(mini):
    other = "tests/test_alpha.py::test_alpha_second_plant"
    problems = _mini_check(mini, _with({"rule:r-one": [other]}))
    assert any(
        p == f"rule:r-one: {other} is not one of the rule's own enforced_by nodes in rules.yml"
        for p in problems
    ), problems


def test_a_file_no_push_and_no_pr_smoke_runs_is_refused(mini):
    problems = _mini_check(
        mini, _with({"gate:alpha-gate": ["tests/test_other.py::test_something_else_entirely"]})
    )
    assert any("tests/test_other.py runs in no pre-push gate" in p for p in problems), problems
    assert any("tests/test_other.py runs in no pr-smoke step" in p for p in problems), problems
    # another workflow running it is not pr-smoke
    other = mini / ".github" / "workflows" / "nightly.yml"
    other.write_text(
        "jobs:\n  n:\n    steps:\n      - run: python -m pytest tests/test_other.py\n", "utf-8"
    )
    try:
        problems = _mini_check(
            mini,
            _with({"gate:alpha-gate": ["tests/test_other.py::test_something_else_entirely"]}),
        )
        assert any("tests/test_other.py runs in no pr-smoke step" in p for p in problems), problems
    finally:
        other.unlink()
    # the same file is fine when the gate-set check is the only thing switched off
    assert not any(
        "runs in no" in p
        for p in _mini_check(
            mini,
            _with({"gate:alpha-gate": ["tests/test_other.py::test_something_else_entirely"]}),
            require_gate_sets=False,
        )
    )


def test_a_guard_mapped_to_a_nonexistent_guard_or_left_unmapped_is_named(mini):
    extra = _with()
    extra["gate:was-removed"] = [_PLANT]
    problems = _mini_check(mini, extra, resolve_nodes=False)
    assert "gate:was-removed: the inventory names a guard that nothing declares" in problems
    missing = _with()
    del missing["rule:r-one"]
    problems = _mini_check(mini, missing, resolve_nodes=False)
    assert "rule:r-one: no test is named that plants its violation and sees it refused" in problems


def test_the_shape_of_the_inventory_is_checked(mini):
    path = mini / "shape.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "guards": [
                    {"guard": "gate:alpha-gate", "fires": [_PLANT], "exempt": True},
                    {"guard": "gate:alpha-gate", "fires": [_PLANT]},
                    {"guard": "gate:pin-tests", "fires": []},
                    {"guard": "rule:r-one", "fires": "not a list"},
                    "a bare string",
                    {"fires": [_PLANT]},
                ]
            }
        ),
        "utf-8",
    )
    mapping, shape = gi.read_inventory(path)
    joined = "\n".join(shape)
    assert "gate:alpha-gate: carries ['exempt']" in joined
    assert "gate:alpha-gate: appears twice" in joined
    assert "gate:pin-tests: `fires` is not a non-empty list" in joined
    assert "rule:r-one: `fires` is not a non-empty list" in joined
    assert "entry #5 is not a mapping" in joined
    assert "entry #6 names no guard" in joined
    # and the gate itself reports them, they are not only the reader's private opinion
    problems = gi.problems_with(mini, path, self_file=_SELF, resolve_nodes=False)
    assert any("carries ['exempt']" in p for p in problems)
    for bad in ({}, {"guards": []}, {"guards": "x"}):
        empty = mini / "empty.yaml"
        empty.write_text(yaml.safe_dump(bad), "utf-8")
        assert gi.read_inventory(empty)[1] == ["empty.yaml has no `guards` list"]


def test_a_workflow_that_runs_a_gate_script_by_path_derives_that_module(mini, tmp_path):
    workflow = mini / ".github" / "workflows" / "extra.yml"
    workflow.write_text(
        "jobs:\n  k:\n    steps:\n      - run: python core/gates/beta.py --self-test\n"
        "      - run: python -m core.gates.gamma\n",
        "utf-8",
    )
    try:
        guards, problems = gi.derive_guards(mini, self_file=_SELF)
        assert "module:core.gates.beta" in guards, guards
        assert problems == ["a manifest runs core.gates.gamma, which does not exist"], problems
        assert "step:extra.yml:k:step-1" in guards
    finally:
        workflow.unlink()


def test_a_step_hook_or_check_nobody_classified_is_a_guard_and_a_stale_exemption_fails(mini):
    (mini / ".pre-commit-config.yaml").write_text(
        "repos:\n  - repo: x\n    hooks:\n      - id: planted-hook\n", "utf-8"
    )
    (mini / "interfaces" / "cli").mkdir(parents=True, exist_ok=True)
    (mini / "interfaces" / "cli" / "ci_gate.py").write_text(
        'CHECKS = [("planted-check", ["x"]), ("other", ["y"])]\n', "utf-8"
    )
    try:
        guards, _ = gi.derive_guards(mini, self_file=_SELF)
        assert "hook:planted-hook" in guards
        assert {"check:ci_gate:planted-check", "check:ci_gate:other"} <= set(guards)
        left_out, problems = gi.derive_guards(
            mini,
            not_derived={
                "hook:planted-hook": "a hook that formats nothing at all here",
                "step:z": "x",
            },
            self_file=_SELF,
        )
        assert "hook:planted-hook" not in left_out
        assert "not_derived names step:z, which nothing declares" in problems
        assert "not_derived step:z: the reason is a shrug" in problems
    finally:
        (mini / ".pre-commit-config.yaml").unlink()
        (mini / "interfaces" / "cli" / "ci_gate.py").unlink()


def test_a_family_that_derives_to_nothing_fails_the_gate(mini):
    problems = _mini_check(mini, _BASE_MAP, resolve_nodes=False, families=("gate", "hook"))
    assert problems == ["no guard of family 'hook' was derived"], problems


def test_a_runnable_gate_module_no_manifest_names_is_still_a_guard(mini):
    extra = mini / "core" / "gates" / "delta.py"
    extra.write_text('if __name__ == "__main__":\n    raise SystemExit(0)\n', "utf-8")
    try:
        guards, _ = gi.derive_guards(mini, self_file=_SELF)
        assert "module:core.gates.delta" in guards
        assert "module:core.gates.beta" not in guards  # not runnable, not named by a manifest
    finally:
        extra.unlink()


def test_the_gate_names_the_files_it_reads_pin_files_from_and_covers_directories(mini):
    assert gi.pin_files(mini, self_file="tests/test_pin.py") == ["tests/test_alpha.py"]
    assert gi.pin_files(mini) == ["tests/test_alpha.py", "tests/test_pin.py"]
    assert gi._covered("tests/evals/test_x.py", {"tests/evals"})
    assert gi._covered("tests/evals/test_x.py", {"tests/evals/test_x.py"})
    assert not gi._covered("tests/evals_other/test_x.py", {"tests/evals"})


def test_a_family_that_derives_to_nothing_is_reported():
    assert gi.require_families(["gate:a", "rule:b"], ["gate", "rule", "pin"]) == [
        "no guard of family 'pin' was derived"
    ]
    assert gi.require_families(["gate:a"], ["gate"]) == []


def test_a_test_marked_skip_is_not_a_fires_test(tmp_path):
    (tmp_path / "test_m.py").write_text(
        "import pytest\n\n\n@pytest.mark.skip(reason='later')\ndef test_a():\n    pass\n\n\n"
        "@pytest.mark.skipif(False, reason='conditional')\ndef test_b():\n    pass\n\n\n"
        "@pytest.mark.xfail\nclass TestC:\n    def test_c(self):\n        pass\n\n\n"
        "class TestD:\n    @pytest.mark.skip\n    def test_d(self):\n        pass\n\n"
        "    def test_e(self):\n        pass\n",
        encoding="utf-8",
    )
    skipped = gi.unconditionally_skipped
    assert skipped(tmp_path, "test_m.py::test_a")
    assert not skipped(tmp_path, "test_m.py::test_b")
    assert skipped(tmp_path, "test_m.py::TestC::test_c")
    assert skipped(tmp_path, "test_m.py::TestD::test_d")
    assert not skipped(tmp_path, "test_m.py::TestD::test_e")


def test_a_module_level_skip_marker_skips_every_node_in_it(tmp_path):
    (tmp_path / "test_a.py").write_text(
        "import pytest\n\npytestmark = pytest.mark.skip\n\n\ndef test_x():\n    pass\n", "utf-8"
    )
    (tmp_path / "test_b.py").write_text(
        "import pytest\n\npytestmark = [pytest.mark.slow, pytest.mark.xfail(reason='no')]\n\n\n"
        "def test_x():\n    pass\n",
        "utf-8",
    )
    (tmp_path / "test_c.py").write_text(
        "import pytest\n\npytestmark = pytest.mark.skipif(False, reason='x')\n\n\ndef test_x():\n    pass\n",
        "utf-8",
    )
    assert gi.unconditionally_skipped(tmp_path, "test_a.py::test_x")
    assert gi.unconditionally_skipped(tmp_path, "test_b.py::test_x")
    assert not gi.unconditionally_skipped(tmp_path, "test_c.py::test_x")
