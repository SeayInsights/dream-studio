"""The kernel source checker, built once per test session from a copy of ``rust/``.

``core.gates.kernel_dependencies`` reads the kernel source with ``rust/ds-kernel-scan``. A test
that runs the gate, or the checker itself, takes this fixture instead of building the program in
the repository: the copy keeps build output out of the checkout, and the build is shared by every
test of the session.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def scanner(tmp_path_factory) -> Path:
    """The path of a built ``ds-kernel-scan`` (the test is skipped when cargo is not installed)."""
    from core.gates import kernel_dependencies as kd

    cargo = kd.find_cargo()
    if cargo is None:
        pytest.skip("cargo is not installed; the Rust workflow and the pre-push gate run this")
    dest = tmp_path_factory.mktemp("scanner") / "rust"
    shutil.copytree(REPO / "rust", dest, ignore=shutil.ignore_patterns("target", ".git"))
    return kd.scanner_binary(cargo, dest)
