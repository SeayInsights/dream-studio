#!/usr/bin/env python3
"""CI gate — run all quality checks and report pass/fail as JSON.

Exit 0 if all checks pass, exit 1 if any fail.
If ANTHROPIC_API_KEY is set, appends a non-blocking advisory review step.

Usage:
    py interfaces/cli/ci_gate.py
    make ci-gate

Full CI splits this across runners so the suite does not run as one 28-minute sequence:
    py interfaces/cli/ci_gate.py --only test --shard 2/6   # one sixth of the test files
    py interfaces/cli/ci_gate.py --skip test               # every other check
With no flags it runs every check, exactly as before.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
# Run as `python interfaces/cli/ci_gate.py`, sys.path[0] is interfaces/cli and `core` is not
# importable. The other gate scripts here make the same insertion for the same reason.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_PYTHON = sys.executable

# Accepted, unfixable-in-place dev-only transitive CVEs, suppressed in the
# blocking security gate (the "Full-CI recovery" the requirements comments defer
# here — WO-DEP-CVE-BUMP 7f9085e7 / ac814dc3). All reach us only through semgrep
# (dev), which hard-pins click~=8.1.8 (<8.2) and mcp==1.23.3, so flooring past
# them forces pip to backtrack semgrep to a source-only build with no Windows
# wheel and breaks the install. Not production dependencies. Revisit when semgrep
# relaxes its pins; see requirements-dev.txt / requirements.txt for the rationale.
#
# The 12 pyjwt CVEs below are the same shape, not the same fix: semgrep>=1.130
# (the floor #848 raised to fix the Windows resolver backtrack) resolves to
# 1.178.0 on PyPI as of 2026-09-30, and every semgrep release from 1.130.0
# through 1.178.0 pins pyjwt~=2.13.0 -- no release relaxes it. pyjwt has no
# 2.13.x point release, so that pin admits only the vulnerable 2.13.0. Eleven
# of the twelve fix in 2.14.0; the twelfth (CVE-2026-101918, disclosed after
# the other eleven were found) fixes in 2.15.0 -- both excluded by the same
# pin. Confirmed in a clean venv: floor-ing pyjwt>=2.14.0 directly does
# not coexist with semgrep's pin -- pip backtracks semgrep to 1.156.0 instead,
# which drops mcp back to 1.23.3 and click back to 8.1.8, silently
# reintroducing the four CVEs immediately above. Zero production imports of the
# third-party `mcp` package anywhere in this repo (grepped) -- reachable only
# through semgrep's own dev-time linting, same as the rest of this list.
#
# The four newer mcp CVEs and the wcmatch one were published after the list above
# and failed Full CI on main from 2026-12-15. Confirmed against PyPI on 2026-12-19:
# semgrep 1.190.0 (the latest) still resolves mcp==1.29.0, and every semgrep release
# from 1.130.0 through 1.190.0 pins wcmatch to the 8.x line, so `wcmatch>=11.2` has
# no resolution at all. Asking for `mcp>=1.30.0` resolves only by backtracking semgrep
# to 1.136.0, the same trap as the pyjwt note above. Zero imports of `wcmatch` in
# this repo either, and neither package is a declared dependency.
#
# A second wcmatch advisory (CVE-2026-141598, fixed 13.0.0) failed Full CI on main from
# 2026-12-22. Re-checked against PyPI that day: semgrep 1.190.0 is still the latest and
# still requires wcmatch~=8.3, so 13.0.0 (the latest is 13.0.2) cannot be installed beside
# any semgrep release. Still zero imports of wcmatch here, and it is not declared in
# requirements.txt or requirements-dev.txt. The same semgrep release now requires
# pyjwt>=2.15.0, so the pyjwt entries above may no longer apply to a fresh resolve; that
# is a separate pruning, not part of this change.
_ACCEPTED_DEV_CVES = (
    "CVE-2026-52870",  # mcp (fixed 1.27.2) — via semgrep
    "CVE-2026-52869",  # mcp (fixed 1.27.2) — via semgrep
    "CVE-2026-59950",  # mcp (fixed 1.28.1) — via semgrep
    "CVE-2026-59951",  # mcp (fixed 1.30.0), via semgrep, which hard-pins mcp==1.29.0
    "PYSEC-2026-2132",  # click (fixed 8.3.3) — via semgrep
    "CVE-2026-101917",  # pyjwt (fixed 2.14.0) — via semgrep
    "CVE-2026-102265",  # pyjwt (fixed 2.14.0) — via semgrep
    "CVE-2026-102266",  # pyjwt (fixed 2.14.0) — via semgrep
    "CVE-2026-102267",  # pyjwt (fixed 2.14.0) — via semgrep
    "CVE-2026-102268",  # pyjwt (fixed 2.14.0) — via semgrep
    "CVE-2026-102269",  # pyjwt (fixed 2.14.0) — via semgrep
    "CVE-2026-102270",  # pyjwt (fixed 2.14.0) — via semgrep
    "CVE-2026-102271",  # pyjwt (fixed 2.14.0) — via semgrep
    "CVE-2026-102272",  # pyjwt (fixed 2.14.0) — via semgrep
    "CVE-2026-102273",  # pyjwt (fixed 2.14.0) — via semgrep
    "CVE-2026-102274",  # pyjwt (fixed 2.14.0) — via semgrep
    "CVE-2026-101918",  # pyjwt (fixed 2.15.0) — via semgrep; disclosed after the other 11
    "CVE-2026-116685",  # mcp (fixed 1.30.0, 2.2.0) — via semgrep, which hard-pins mcp==1.29.0
    "CVE-2026-116684",  # mcp (fixed 1.30.0, 2.2.0) — via semgrep, which hard-pins mcp==1.29.0
    "CVE-2026-116686",  # mcp (fixed 1.30.0, 2.2.0) — via semgrep, which hard-pins mcp==1.29.0
    "CVE-2026-115563",  # mcp (fixed 1.30.0, 2.2.0) — via semgrep, which hard-pins mcp==1.29.0
    "CVE-2026-132276",  # wcmatch (fixed 11.2) — via semgrep, which pins wcmatch to the 8.x line
    "CVE-2026-141598",  # wcmatch (fixed 13.0.0) — via semgrep, which pins wcmatch to the 8.x line
)

_PIP_AUDIT_IGNORES = [arg for cve in _ACCEPTED_DEV_CVES for arg in ("--ignore-vuln", cve)]

# ONE HOME PER CHECK. format and lint-baseline used to run here, in pr-smoke, AND
# in the pre-push gate -- three times for the same answer, and this copy runs
# POST-MERGE, where a formatting failure is discovered after it is already on main.
# They now run in pre-push only, where the fix is `black .` before you push.
# What is left here is the full test suite, which nothing else runs.
CHECKS = [
    ("test", [_PYTHON, "-m", "pytest", "tests/", "-q"]),
    (
        "agents-md-fresh",
        [_PYTHON, "-m", "integrations.compiler.agents_md", "--check"],
    ),
    (
        "contract-docs-drift",
        [_PYTHON, "interfaces/cli/contract_docs_drift_gate.py"],
    ),
    (
        "contract-atlas-lifecycle",
        [_PYTHON, "interfaces/cli/contract_atlas_lifecycle_gate.py"],
    ),
    (
        "blast-radius",
        [_PYTHON, "-m", "core.gates.blast_radius"],
    ),
    (
        "security",
        [_PYTHON, "-m", "pip_audit", "-r", "requirements-dev.txt", "-r", "requirements.txt"]
        + _PIP_AUDIT_IGNORES,
    ),
]


def _isolated_check_env() -> dict[str, str]:
    env = os.environ.copy()
    isolated_home = Path(tempfile.mkdtemp(prefix="dream-studio-ci-home-"))
    dream_studio_home = isolated_home / ".dream-studio"
    state_dir = dream_studio_home / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    env["DREAM_STUDIO_HOME"] = str(dream_studio_home)
    env["DREAM_STUDIO_DB_PATH"] = str(state_dir / "studio.db")
    env["GITHUB_ACTIONS"] = env.get("GITHUB_ACTIONS", "true")
    # The checks below are started by this runner, not by a person: say so, so a gate that
    # records a bypass is attributed to it rather than to "direct".
    env["DREAM_STUDIO_GATE_INVOCATION"] = "ci_gate"
    env["HOME"] = str(isolated_home)
    env["USERPROFILE"] = str(isolated_home)
    # contract-docs-drift honors DREAM_STUDIO_CHANGED_FILES as an override that
    # bypasses git-based diffing entirely -- see pre-push.yaml's docs-drift env
    # for the same pin and the reasoning. Runner shells are normally clean, but
    # this check also runs wherever ci_gate.py is invoked directly.
    env["DREAM_STUDIO_CHANGED_FILES"] = ""
    return env


def _isolated_test_env() -> dict[str, str]:
    env = os.environ.copy()
    isolated_home = Path(tempfile.mkdtemp(prefix="dream-studio-ci-home-"))
    # Use a separate temp dir for the DB. conftest.guard_real_homedir checks
    # whether DREAM_STUDIO_DB_PATH differs from Path.home()/".dream-studio"/...
    # If HOME and DREAM_STUDIO_DB_PATH share the same base, the guard's
    # _db_redirected flag is False and it fires on every DB write.
    db_tmp = Path(tempfile.mkdtemp(prefix="dream-studio-ci-db-"))
    state_dir = db_tmp / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    env.pop("DREAM_STUDIO_HOME", None)
    env["DREAM_STUDIO_DB_PATH"] = str(state_dir / "studio.db")
    env["GITHUB_ACTIONS"] = env.get("GITHUB_ACTIONS", "true")
    env["HOME"] = str(isolated_home)
    env["USERPROFILE"] = str(isolated_home)
    return env


def _extract_failing_tests(output: str) -> list[str]:
    """Parse pytest output and return FAILED test node IDs (strips ` - reason` suffix)."""
    result = []
    for line in output.splitlines():
        if line.startswith("FAILED "):
            node_id = line.removeprefix("FAILED ").strip()
            # pytest appends ` - <reason>` — strip it
            if " - " in node_id:
                node_id = node_id.split(" - ", 1)[0]
            result.append(node_id)
    return result


def run_check(name: str, cmd: list[str], extra_env: dict[str, str] | None = None) -> dict:
    env = _isolated_test_env() if name == "test" else _isolated_check_env()
    if extra_env:
        env.update(extra_env)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=REPO_ROOT,
            env=env,
        )
        passed = result.returncode == 0
        output = (result.stdout + result.stderr).strip()
    except FileNotFoundError as e:
        passed = False
        output = f"command not found: {e}"
    record: dict = {"name": name, "passed": passed, "output": output}
    if name == "test":
        record["failing_tests"] = [] if passed else _extract_failing_tests(output)
    return record


def run_advisory() -> dict | None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        result = subprocess.run(
            ["claude", "--print", "review: check PR for regressions"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        return {
            "name": "advisory_review",
            "passed": True,
            "output": (result.stdout + result.stderr).strip(),
        }
    except Exception as e:
        return {"name": "advisory_review", "passed": True, "output": f"skipped: {e}"}


_SHARD_PLUGIN = "core.gates.shard_plugin"


def _names(raw: str | None) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def select_checks(
    only: str | None = None,
    skip: str | None = None,
    shard: str | None = None,
) -> list[tuple[str, list[str], dict[str, str]]]:
    """The ``(name, command, extra_env)`` triples to run for these flags.

    A name that matches no check is an error, never an empty selection: a typo in a workflow
    (``--only tests``) would otherwise run nothing and report green.
    """
    known = [name for name, _ in CHECKS]
    wanted, dropped = _names(only), _names(skip)
    if only is not None and skip is not None:
        raise ValueError("--only and --skip cannot be combined")
    for name in wanted + dropped:
        if name not in known:
            raise ValueError(f"unknown check {name!r}; the checks are: {', '.join(known)}")
    if only is not None and not wanted:
        raise ValueError("--only names no check")

    selected = [(n, c) for n, c in CHECKS if (n in wanted if wanted else n not in dropped)]
    if not selected:
        raise ValueError("these flags leave no check to run")

    if shard is not None:
        if "test" not in [n for n, _ in selected]:
            raise ValueError("--shard applies to the test check, which these flags do not run")
        from core.gates.shard_plugin import ENV_VAR, parse_shard

        parse_shard(shard)  # reject a malformed spec here, not after a runner has started
        return [
            # --durations and -rs: each slice reports where its time went and why each skipped
            # test skipped, so a slice that runs long or skips more than expected can be
            # explained from its own log instead of guessed at.
            (
                (n, c + ["--durations=25", "-rs", "-p", _SHARD_PLUGIN], {ENV_VAR: shard})
                if n == "test"
                else (n, c, {})
            )
            for n, c in selected
        ]
    return [(n, c, {}) for n, c in selected]


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the CI gate checks and report JSON.")
    parser.add_argument("--only", help="comma-separated checks to run, and nothing else")
    parser.add_argument("--skip", help="comma-separated checks to leave out")
    parser.add_argument(
        "--shard",
        metavar="I/N",
        help="run only the I-th of N slices of the test files (needs the test check)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the selected checks, commands and environment, and run nothing",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    try:
        selected = select_checks(args.only, args.skip, args.shard)
    except ValueError as exc:
        print(f"ci_gate: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.dry_run:
        plan = [{"name": n, "command": c, "env": e} for n, c, e in selected]
        print(json.dumps({"dry_run": True, "checks": plan}, indent=2))
        sys.exit(0)

    results = [run_check(name, cmd, extra_env) for name, cmd, extra_env in selected]

    # A shard is one slice of one check; the advisory review belongs to the whole run.
    advisory = run_advisory() if args.shard is None else None
    if advisory:
        results.append(advisory)

    overall = all(r["passed"] for r in results if r["name"] != "advisory_review")

    # Print failures to stderr BEFORE the JSON so they're visible even if the
    # full JSON output is truncated in CI logs (the output field can be megabytes).
    if not overall:
        for r in results:
            if not r["passed"] and r["name"] != "advisory_review":
                tail = (r["output"] or "")[-3000:]
                print(f"\n--- FAILED: {r['name']} ---\n{tail}", file=sys.stderr)

    output = {
        "status": "pass" if overall else "fail",
        **({"shard": args.shard} if args.shard else {}),
        "checks": [{**r, "output": (r["output"] or "")[-2000:]} for r in results],
    }
    print(json.dumps(output, indent=2))
    sys.exit(0 if overall else 1)


if __name__ == "__main__":
    main()
