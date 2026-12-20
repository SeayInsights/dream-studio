"""The two dev-only CVE ignore lists must name the same advisories.

``interfaces/cli/ci_gate.py`` (``_ACCEPTED_DEV_CVES``) is the blocking Full-CI
security gate that runs on ``main``. ``.github/workflows/ci.yml`` carries a second
copy for the pr-smoke "Dependency vulnerability scan" step. Both comments say
"kept in sync" and nothing enforced it, so a CVE added to one list and not the
other turns main red (or hides the failure from the PR) with no signal pointing at
the missing line.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from interfaces.cli.ci_gate import _ACCEPTED_DEV_CVES

_CI_YML = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
_STEP = "Dependency vulnerability scan"


def _ci_yml_ignores() -> set[str]:
    workflow = yaml.safe_load(_CI_YML.read_text(encoding="utf-8"))
    steps = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if step.get("name") == _STEP
    ]
    assert len(steps) == 1, f"expected exactly one {_STEP!r} step in ci.yml, found {len(steps)}"
    return set(re.findall(r"--ignore-vuln\s+(\S+)", steps[0]["run"]))


def test_ci_yml_ignores_the_same_advisories_as_the_blocking_gate() -> None:
    in_ci_yml = _ci_yml_ignores()
    in_gate = set(_ACCEPTED_DEV_CVES)

    assert in_ci_yml == in_gate, (
        "ci.yml and ci_gate.py disagree about which dev-only CVEs are accepted. "
        f"Only in ci.yml: {sorted(in_ci_yml - in_gate)}. "
        f"Only in ci_gate.py: {sorted(in_gate - in_ci_yml)}."
    )


def test_the_blocking_gate_lists_no_advisory_twice() -> None:
    assert len(_ACCEPTED_DEV_CVES) == len(set(_ACCEPTED_DEV_CVES))
