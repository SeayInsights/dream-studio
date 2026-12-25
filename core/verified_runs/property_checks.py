"""Run the Hypothesis properties a contract supplies, as checks against the captured tree (work order 31e0eacd).

A property is turned into a test (``contract.generate_property_test``) only when the contract supplies typed inputs and an
expected value or invariant that does not restate the implementation. The test is written outside the tree being checked
and run with the tree on the import path, so it leaves the tree exactly as captured. Its result is a ``check`` payload
that says what it is: a generated property test, whose pass is evidence for the stated property on the inputs generated.
"""

from __future__ import annotations

import importlib.util
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.verified_runs.check_runner import CheckError, pytest_argv, run_check
from core.verified_runs.contract import Contract, Gap, PropertyRejected, generate_property_test
from core.verified_runs.pyfunctions import extract_functions, read_source


@dataclass
class PropertyRun:
    checks: list[dict[str, Any]] = field(default_factory=list)
    gaps: list[Gap] = field(default_factory=list)


def hypothesis_available() -> bool:
    return importlib.util.find_spec("hypothesis") is not None


def run_properties(
    workspace: Path,
    tree_hash: str,
    contract: Contract,
    timeout_s: float = 180.0,
    *,
    isolated: bool = False,
    check_image: str | None = None,
    check_backend: str = "docker",
    wsl_distro: str = "Ubuntu",
) -> PropertyRun:
    """Generate and run every property of ``contract``. A property that cannot be turned into a test is a gap."""
    out = PropertyRun()
    path, _, qualname = contract.function.partition("::")
    source, _ = read_source(workspace / path)
    target = extract_functions(source, path).get(qualname)
    for prop in contract.properties:
        if target is None:
            out.gaps.append(
                Gap(contract.function, prop.id, "the function is not in the captured tree")
            )
            continue
        if not prop.id.isidentifier():
            out.gaps.append(
                Gap(contract.function, prop.id, "a property id must be a plain identifier")
            )
            continue
        try:
            text = generate_property_test(prop, target, source)
        except PropertyRejected as exc:
            out.gaps.append(Gap(contract.function, prop.id, f"no test was generated: {exc}"))
            continue
        # A property run in the container uses the container's Hypothesis (the image installs it); only a run on this
        # machine needs it here. Asking this machine about a run that is not on it made every property a gap wherever
        # Hypothesis was not installed, though the check would have run.
        if not isolated and not hypothesis_available():
            out.gaps.append(
                Gap(
                    contract.function,
                    prop.id,
                    "hypothesis is not installed here, so the property was not run",
                )
            )
            continue
        with tempfile.TemporaryDirectory(prefix="studio-property-") as tmp:
            test_file = Path(tmp) / f"test_property_{prop.id}.py"
            test_file.write_text(text, encoding="utf-8")
            try:
                container_test = f"/workspace/test_studio_property_{prop.id}.py"
                result = run_check(
                    workspace,
                    pytest_argv(
                        container_test if isolated else str(test_file),
                        "--rootdir",
                        "/workspace" if isolated else tmp,
                    ),
                    check_id=f"property:{contract.function}:{prop.id}",
                    tree_hash=tree_hash,
                    covers=[contract.function],
                    purpose=f"generated property test: {' '.join(prop.text.split())}",
                    timeout_s=timeout_s,
                    extra_env={"PYTHONPATH": str(workspace)},
                    isolated=isolated,
                    check_image=check_image,
                    extra_files={test_file: container_test} if isolated else None,
                    check_backend=check_backend,
                    wsl_distro=wsl_distro,
                )
            except CheckError as exc:
                out.gaps.append(
                    Gap(contract.function, prop.id, f"the property test could not be run: {exc}")
                )
                continue
        result["kind"] = "generated_property"
        result["evidence_for"] = (
            f"the property as stated ({prop.id}), on the inputs Hypothesis generated; this is not a proof of correctness"
        )
        out.checks.append(result)
    return out
