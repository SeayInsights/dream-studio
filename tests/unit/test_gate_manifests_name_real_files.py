"""Every test file a gate manifest names must exist.

Three times in one day a manifest pointed at a file an earlier cull had deleted:

  canonical/workflows/pre-push.yaml  4 dead entries in `pin-tests`, so pytest
                                      errored on a missing path and the gate
                                      failed before running anything
  .github/workflows/ci.yml            test_gate_fixture_resurrection.py in the
                                      focused smoke list, deleted in 3b2dc373
  canonical/policies/review_checks.yaml  six checks naming evals that had been
                                      removed on purpose

The shape is always the same: a cull removes the thing and leaves the reference,
and nothing reads the reference until a push is already blocked by it. The cost
is not the broken gate -- it is that the gate fails for a reason unrelated to the
change being pushed, so whoever hits it learns nothing about their own work.

This is deliberately cheap and structural: it resolves paths, runs no tests, and
checks BOTH manifests, because fixing one at a time is what let this recur.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PRE_PUSH = REPO_ROOT / "canonical" / "policies" / "pre-push.yaml"
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def test_harness_gate_manifest_is_under_policies(tmp_path):
    from core.gates.pre_push import DEFAULT_MANIFEST, load_manifest
    from core.projects.standards import GATE_MANIFEST_PATHS, gate_manifest_for

    assert DEFAULT_MANIFEST == PRE_PUSH
    assert PRE_PUSH.is_file()
    assert not (REPO_ROOT / "canonical" / "workflows" / "pre-push.yaml").exists()
    assert load_manifest() == yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))
    assert ("canonical", "policies", "pre-push.yaml") in GATE_MANIFEST_PATHS
    assert ("canonical", "workflows", "pre-push.yaml") not in GATE_MANIFEST_PATHS

    policy = tmp_path / "canonical" / "policies" / "pre-push.yaml"
    policy.parent.mkdir(parents=True)
    policy.write_text("gates: []\n", encoding="utf-8")
    legacy = tmp_path / "canonical" / "workflows" / "pre-push.yaml"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("gates: [legacy]\n", encoding="utf-8")
    resolved, error = gate_manifest_for(tmp_path)
    assert error is None
    assert resolved == policy


def _named_test_paths(text: str) -> list[str]:
    """Every tests/... path token in a blob of manifest text."""
    out = []
    for token in text.replace(",", " ").split():
        token = token.strip("\"'")
        if token.startswith("tests/") and token.endswith(".py"):
            out.append(token)
    return out


def test_pre_push_manifest_names_only_files_that_exist():
    gates = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))["gates"]
    missing = []
    for gate in gates:
        for token in gate.get("command") or []:
            token = str(token)
            if token.startswith("tests/") and token.endswith(".py"):
                if not (REPO_ROOT / token).is_file():
                    missing.append(f"{gate['id']}: {token}")
    assert not missing, (
        "pre-push gates name test files that do not exist, so the gate fails before it"
        " runs anything:\n  " + "\n  ".join(missing)
    )


def test_ci_workflow_names_only_files_that_exist():
    missing = [
        token
        for token in _named_test_paths(CI.read_text(encoding="utf-8"))
        if not (REPO_ROOT / token).is_file()
    ]
    assert not missing, (
        "ci.yml names test files that do not exist, so the step fails on a missing path"
        " rather than on the change being tested:\n  " + "\n  ".join(sorted(set(missing)))
    )


def test_every_pre_push_gate_command_resolves():
    """A gate naming a module nobody wrote is the same defect one layer up, and it
    is how four review lanes shipped claiming detectors that did not exist."""
    import importlib

    gates = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))["gates"]
    broken = []
    for gate in gates:
        command = [str(c) for c in (gate.get("command") or [])]
        if "-m" in command:
            module = command[command.index("-m") + 1]
            try:
                importlib.import_module(module)
            except Exception as exc:  # noqa: BLE001 - any import failure is the finding
                broken.append(f"{gate['id']}: {module} ({type(exc).__name__})")
        elif len(command) > 1 and command[1].endswith(".py"):
            if not (REPO_ROOT / command[1]).is_file():
                broken.append(f"{gate['id']}: {command[1]} (missing file)")
    assert not broken, "pre-push gates whose command does not resolve:\n  " + "\n  ".join(broken)


READINESS_TEST = "tests/unit/test_repo_publication_readiness.py"


def test_publication_readiness_is_in_a_gate_set():
    """The check that says whether the public repository is safe to publish ran in no gate
    set, and main runs no full suite, so it went red on placeholder paths and nobody knew
    (DEF-22). It must be named by a blocking pre-push gate AND by the pr-smoke job."""
    assert (REPO_ROOT / READINESS_TEST).is_file()

    gates = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))["gates"]
    carriers = [
        gate["id"]
        for gate in gates
        if READINESS_TEST in [str(token) for token in gate.get("command") or []]
        and gate.get("tier", "blocking") == "blocking"
    ]
    assert carriers, f"no blocking pre-push gate runs {READINESS_TEST}"
    assert READINESS_TEST in _named_test_paths(
        CI.read_text(encoding="utf-8")
    ), f"ci.yml pr-smoke does not run {READINESS_TEST}"


def _gate_module_is_referenced(module: str, texts: dict[str, str]) -> bool:
    """True when anything outside the module itself and the tests names it: a manifest
    or workflow command, a `core.gates.<m>` import, a path, or a sibling import."""
    import re

    pattern = re.compile(
        rf"core[./]gates[./]{module}\b"
        rf"|from core\.gates import[^\n]*\b{module}\b"
        rf"|from \. import[^\n]*\b{module}\b"
        rf"|from \.{module} import"
    )
    own = f"core/gates/{module}.py"
    return any(pattern.search(text) for path, text in texts.items() if path != own)


def _non_test_sources() -> dict[str, str]:
    import subprocess

    tracked = subprocess.run(
        ["git", "ls-files"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=REPO_ROOT,
        timeout=60,
        check=True,
    ).stdout.splitlines()
    suffixes = (".py", ".yaml", ".yml", ".toml", ".json")
    return {
        path: (REPO_ROOT / path).read_text(encoding="utf-8", errors="replace")
        for path in tracked
        if path.endswith(suffixes)
        and not path.startswith("tests/")
        and (REPO_ROOT / path).is_file()
    }


def test_revert_commit_format_guard_is_wired_or_deleted():
    """core/gates/revert_commit_format.py was wired as the `revert-format` pre-push gate
    (R5, #575) and the gate was removed on purpose with twelve other bookkeeping gates
    (#752), leaving the module and a test that only called it: a check wired to nothing.
    The rule is not wanted, so the module is deleted. The general form is the guard: a
    module in core/gates that no manifest, workflow or importer names is a gate that
    runs nowhere, and it fails here rather than waiting to be found."""
    assert not (REPO_ROOT / "core" / "gates" / "revert_commit_format.py").exists()
    assert "revert_commit_format" not in PRE_PUSH.read_text(encoding="utf-8")

    texts = _non_test_sources()
    orphans = sorted(
        path.stem
        for path in (REPO_ROOT / "core" / "gates").glob("*.py")
        if path.stem != "__init__" and not _gate_module_is_referenced(path.stem, texts)
    )
    assert not orphans, (
        "core/gates modules that no manifest, workflow or importer names, so nothing"
        " runs them:\n  " + "\n  ".join(orphans) + "\nWire each into"
        " canonical/policies/pre-push.yaml or delete it with its test."
    )


def test_python_inventory_gate_runs_in_pr_smoke_and_pre_push():
    """A gate that only the local hook runs is skipped by `--no-verify`; the inventory gate is also a
    pr-smoke step, with its test file, and every path both manifests name for it exists."""
    import importlib

    ci = yaml.safe_load(CI.read_text(encoding="utf-8"))
    steps = [step for job in ci["jobs"].values() for step in job.get("steps", [])]
    commands = [str(step.get("run", "")) for step in steps]
    assert any(c.strip() == "python -m core.gates.python_inventory" for c in commands), commands
    assert any(
        "python -m pytest" in c and "tests/unit/test_python_inventory.py" in c for c in commands
    )
    assert (REPO_ROOT / "tests" / "unit" / "test_python_inventory.py").is_file()
    assert importlib.util.find_spec("core.gates.python_inventory") is not None
    gates = yaml.safe_load(PRE_PUSH.read_text(encoding="utf-8"))["gates"]
    gate = next(g for g in gates if g["id"] == "python-inventory")
    assert gate["command"][-2:] == ["-m", "core.gates.python_inventory"] or (
        "core.gates.python_inventory" in gate["command"]
    )
    pins = next(g for g in gates if g["id"] == "pin-tests")
    assert "tests/unit/test_python_inventory.py" in " ".join(map(str, pins["command"]))
