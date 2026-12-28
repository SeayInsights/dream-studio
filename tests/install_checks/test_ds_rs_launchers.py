"""The launchers `ds self-install` writes, run against the REAL `ds-rs` binary.

`tests/unit/test_launcher_ds_rs_first.py` proves the launcher protocol against stub binaries.
This proves the real binary speaks it: it answers `ds spool ingest` in a home it can serve, and
declines with the exit code the launcher falls back on everywhere else (an unrouted command; a
home with no authority), so Python runs. The Python leg is a stub that says it ran.

Machine-specific and marked install_check: it needs the binary (`DS_RS_BIN`) and FAILS, never
skips, when it is absent. The Rust CI job runs it against the release build.

    DS_RS_BIN=rust/target/debug/ds-rs py -m pytest -m install_check tests/install_checks/test_ds_rs_launchers.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from core import self_install as si
from core.config.sqlite_bootstrap import bootstrap_database
from tests.unit.test_launcher_ds_rs_first import KINDS, Rig

pytestmark = pytest.mark.install_check


def _real_binary() -> Path:
    named = os.environ.get("DS_RS_BIN")
    assert named and Path(named).is_file(), "ds-rs is not built: set DS_RS_BIN to the binary"
    return Path(named)


@pytest.fixture(params=KINDS)
def real(request, tmp_path, monkeypatch) -> Rig:
    binary = _real_binary()
    monkeypatch.setenv("DREAM_STUDIO_CREATE_AUTHORITY", "1")
    rig = Rig(tmp_path, request.param, with_rs=False)
    rig.rs.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(binary, rig.rs)
    (rig.home / "state").mkdir(parents=True, exist_ok=True)
    return rig


def _text(rig: Rig, *args: str) -> tuple[int, str, str]:
    """(exit code, stdout, which implementation answered) through the launcher."""
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("DS_", "STUB_", "DREAM_STUDIO"))
    }
    if rig.kind == "ps1":
        ps = shutil.which("pwsh") or shutil.which("powershell")
        cmd = [
            ps,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(rig.launcher),
            *args,
        ]
    else:
        cmd = [str(rig.launcher), *args]
    proc = subprocess.run(
        cmd, env=env, capture_output=True, text=True, encoding="utf-8", timeout=300
    )
    who = "python" if '"who": "python"' in proc.stdout else "rust"
    return proc.returncode, proc.stdout, who


def test_the_real_binary_passes_the_installers_own_check(tmp_path):
    si._check_ds_rs(_real_binary())


def test_ds_spool_ingest_is_answered_by_the_real_binary_in_a_home_it_can_serve(real):
    bootstrap_database(real.home / "state" / "studio.db")
    code, out, who = _text(real, "spool", "ingest")
    assert (code, who) == (0, "rust"), out
    assert out.strip() == "no events to ingest"


def test_a_command_the_real_binary_does_not_have_runs_in_python(real):
    bootstrap_database(real.home / "state" / "studio.db")
    code, out, who = _text(real, "version")
    assert (code, who) == (7, "python"), out


def test_a_home_with_no_authority_is_left_to_python_by_the_real_binary(real):
    code, out, who = _text(real, "spool", "ingest")
    assert (code, who) == (7, "python"), out
