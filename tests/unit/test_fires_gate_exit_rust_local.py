"""rust_local (gate rust-local): a failing cargo step makes main() return 1 and name the step.

``main()`` runs three cargo commands in order (fmt, clippy, test) and returns 1 at the first one
whose return code is not 0. The faked cargo here succeeds for every step except the one under
test, which exits 1 with a message. Each step has its own test, so a gate that checked only one
return code (or none) fails the others. The kernel dependency check after cargo is faked to
pass, so a 1 can only come from the cargo step. A step that fails must also stop the run.
"""

from __future__ import annotations

import pytest

from core.gates import rust_local


@pytest.fixture
def cargo_fails_at(monkeypatch):
    """``cargo_fails_at(step)``: every cargo command passes except the one for ``step``."""
    ran: list[str] = []

    def install(step: str) -> list[str]:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        monkeypatch.setattr(rust_local, "changed_files", lambda: ["rust/ds-store/src/lib.rs"])
        monkeypatch.setattr(rust_local, "find_cargo", lambda: "cargo")
        monkeypatch.setattr(rust_local.kernel_dependencies, "check", lambda repo_root: [])

        def run(cmd, **kwargs):
            ran.append(cmd[1])
            failed = cmd[1] == step
            out = f"error: planted failure in cargo {step}\n" if failed else ""
            return type("Done", (), {"returncode": 1 if failed else 0, "stdout": out})()

        monkeypatch.setattr(rust_local.subprocess, "run", run)
        return ran

    return install


def test_cargo_fmt_failing_makes_main_return_1_and_names_fmt(cargo_fails_at, capsys):
    ran = cargo_fails_at("fmt")

    assert rust_local.main() == 1

    err = capsys.readouterr().err
    assert "FAILED: cargo fmt" in err
    assert ran == ["fmt"], "a failed step must stop the run"


def test_cargo_clippy_failing_makes_main_return_1_and_names_clippy(cargo_fails_at, capsys):
    ran = cargo_fails_at("clippy")

    assert rust_local.main() == 1

    err = capsys.readouterr().err
    assert "FAILED: cargo clippy" in err
    assert ran == ["fmt", "clippy"], "a failed step must stop the run"


def test_cargo_test_failing_makes_main_return_1_and_names_test(cargo_fails_at, capsys):
    ran = cargo_fails_at("test")

    assert rust_local.main() == 1

    err = capsys.readouterr().err
    assert "FAILED: cargo test" in err
    assert ran == ["fmt", "clippy", "test"]
