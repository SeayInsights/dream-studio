"""Deterministic check execution for verified-run unit tests.

This is a test double for result and tree handling. It does not prove host
containment; install checks exercise the real Docker and WSL boundaries.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path, PurePosixPath

import pytest

from tests.helpers.odd_home_authority import odd_home  # noqa: F401 - shared fixture
from tests.helpers.kernel_scanner import scanner  # noqa: F401 - shared fixture


@pytest.fixture(autouse=True)
def _verified_run_unit_check_runner(monkeypatch, request):
    if not request.node.path.name.startswith("test_verified_run_"):
        return

    from core.verified_runs import check_runner, mutation, session
    from core.verified_runs.check_runner import ENV_NAMES
    from core.verified_runs.proc import run_bounded
    from core.verified_runs.protected_checks import IsolatedRun
    from core.verified_runs.providers.base import PROVIDER_ENV

    def run_snapshot(
        source,
        argv,
        *,
        image=None,
        timeout_s=300,
        extra_files=None,
        max_output=4000,
        backend="docker",
        wsl_distro="Ubuntu",
    ):
        del image, backend, wsl_distro
        with tempfile.TemporaryDirectory(prefix="studio-unit-check-") as temp:
            snapshot = Path(temp) / "workspace"
            if any(candidate.is_symlink() for candidate in source.rglob("*")):
                raise AssertionError("unit check source contains a link")
            shutil.copytree(
                source,
                snapshot,
                ignore=shutil.ignore_patterns(
                    ".git", "__pycache__", ".pytest_cache", ".hypothesis", ".dream-studio"
                ),
            )
            for host, target in (extra_files or {}).items():
                if not target.startswith("/workspace/") or ".." in PurePosixPath(target).parts:
                    raise AssertionError("unit check target leaves the snapshot")
                relative = target.removeprefix("/workspace/")
                destination = snapshot / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(host, destination)
            command = [
                (
                    str(snapshot) + arg.removeprefix("/workspace")
                    if arg == "/workspace" or arg.startswith("/workspace/")
                    else arg
                )
                for arg in argv
            ]
            env = {name: os.environ[name] for name in ENV_NAMES if name in os.environ}
            env.update(
                {
                    "PYTHONPATH": str(snapshot),
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONUTF8": "1",
                    PROVIDER_ENV: "1",
                }
            )
            ran = run_bounded(command, snapshot, env, timeout_s, max_output=max_output)
            return IsolatedRun(
                ran.exit_code, ran.timed_out, ran.output_tail, ran.output_chars, ran.duration_s
            )

    monkeypatch.setattr(check_runner, "run_isolated", run_snapshot)
    monkeypatch.setattr(mutation, "run_isolated", run_snapshot)

    # The run checks the selected runtime before starting a provider; the double runs on the host, so there is
    # nothing to ask. A test of the preflight itself patches this name again.
    def skip_preflight(image, *, backend="docker", wsl_distro="Ubuntu", source=None, checks=()):
        del image, backend, wsl_distro, source, checks

    monkeypatch.setattr(session, "preflight_isolation", skip_preflight)
