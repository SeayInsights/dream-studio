"""The launchers `ds self-install` writes try the Rust `ds-rs ds` first, then run Python.

`ds-rs ds ARGS` answers the commands Rust has with Python's exact output, and exits 78 (or 2,
a binary too old to know `ds`) before it reads standard input or prints a byte when only
Python can answer. So the launcher's contract is: run ds-rs; if it exits 78 or 2 run Python with
the same arguments and the same, untouched, stdin; otherwise return what ds-rs returned.

These run the launchers that `core.self_install` generates, for real, against stub binaries
that record what they were called with. The platform's launcher kinds are each exercised: the
`ds.cmd` and `ds.ps1` on Windows, the POSIX `ds` elsewhere (a stub is an exe built over a
zipapp on Windows, a script with a shebang elsewhere).
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from core import self_install as si

WINDOWS = os.name == "nt"

RS_STUB = (
    "import json, os, sys\n"
    "code = int(os.environ.get('STUB_RS_EXIT', '0'))\n"
    "if code not in (78, 2):  # a declining ds-rs prints nothing\n"
    "    print(json.dumps({'who': 'rust', 'argv': sys.argv[1:]}))\n"
    "sys.exit(code)\n"
)
PY_STUB = (
    "import json, sys\n"
    "data = sys.stdin.buffer.read()\n"
    "print(json.dumps({'who': 'python', 'argv': sys.argv[1:], 'stdin': data.decode('utf-8')}))\n"
    "sys.exit(7)\n"
)


def _write_stub(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if WINDOWS:
        from pip._vendor import distlib

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("__main__.py", source)
        stub = Path(distlib.__file__).parent / "t64.exe"
        path.write_bytes(
            stub.read_bytes() + b"#!" + sys.executable.encode() + b"\r\n" + buf.getvalue()
        )
    else:
        path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
        path.chmod(0o755)


def _powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


KINDS = [
    pytest.param(
        "cmd", marks=pytest.mark.skipif(not WINDOWS, reason="ds.cmd is the Windows launcher")
    ),
    pytest.param(
        "ps1",
        marks=pytest.mark.skipif(
            not WINDOWS or _powershell() is None, reason="ds.ps1 is the Windows launcher"
        ),
    ),
    pytest.param("sh", marks=pytest.mark.skipif(WINDOWS, reason="the POSIX launcher")),
]


class Rig:
    """A home with a stub installed app and a stub ds-rs, and the launcher of one kind."""

    def __init__(self, tmp_path: Path, kind: str, *, with_rs: bool = True) -> None:
        self.home = tmp_path / "home"
        self.kind = kind
        _write_stub(si.venv_ds(self.home / "app" / "current" / "venv"), PY_STUB)
        self.rs = si.ds_rs_path(self.home)
        if with_rs:
            _write_stub(self.rs, RS_STUB)
        if kind == "ps1":
            self.launcher = tmp_path / "ds.ps1"
            self.launcher.write_text(
                si.delegating_launchers(self.home)["ds.ps1"], encoding="utf-8", newline=""
            )
        else:
            self.launcher = si.launcher_path(self.home)
            self.launcher.parent.mkdir(parents=True, exist_ok=True)
            self.launcher.write_text(si.launcher_content(self.home), encoding="utf-8", newline="")
            if not WINDOWS:
                self.launcher.chmod(0o755)

    def run(
        self, *args: str, rs_exit: int = 0, stdin: str | None = None, **env: str
    ) -> tuple[int, list[dict]]:
        full = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("DS_", "STUB_", "DREAM_STUDIO"))
        }
        full["STUB_RS_EXIT"] = str(rs_exit)
        full.update(env)
        if self.kind == "ps1":
            ps = _powershell()
            assert ps is not None
            base = [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
            if stdin is None:
                cmd = [*base, "-File", str(self.launcher), *args]
            else:
                # Piped input reaches a script only through the pipeline.
                quoted = " ".join("'" + a.replace("'", "''") + "'" for a in args)
                piped = "'" + stdin.replace("'", "''") + "'"
                cmd = [
                    *base,
                    "-Command",
                    f"{piped} | & '{self.launcher}' {quoted}; exit $LASTEXITCODE",
                ]
            proc = subprocess.run(
                cmd, env=full, capture_output=True, text=True, encoding="utf-8", timeout=120
            )
        else:
            proc = subprocess.run(
                [str(self.launcher), *args],
                env=full,
                input=stdin,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
        lines = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
        return proc.returncode, lines


@pytest.fixture(params=KINDS)
def rig(request, tmp_path) -> Rig:
    return Rig(tmp_path, request.param)


def test_a_command_ds_rs_answers_is_answered_by_it_and_python_never_runs(rig):
    code, out = rig.run("spool", "ingest", rs_exit=0)
    assert code == 0
    assert [o["who"] for o in out] == ["rust"]
    assert out[0]["argv"] == ["ds", "--home", str(rig.home), "spool", "ingest"]


def test_the_exit_code_ds_rs_returns_is_the_launchers(rig):
    code, out = rig.run("spool", "ingest", rs_exit=1)
    assert code == 1
    assert [o["who"] for o in out] == ["rust"]


@pytest.mark.parametrize("declined", [78, 2])
def test_a_declining_ds_rs_hands_the_same_arguments_to_python(rig, declined):
    code, out = rig.run("version", "--flag", rs_exit=declined)
    assert code == 7, "Python's exit code, not Rust's"
    assert [o["who"] for o in out] == ["python"], "the decliner printed nothing and Python ran once"
    assert out[0]["argv"] == ["--home", str(rig.home), "version", "--flag"]


def test_python_gets_the_standard_input_ds_rs_declined_without_reading(rig):
    code, out = rig.run("files", "write", "n.md", rs_exit=78, stdin="caf\u00e9 piped\n")
    assert code == 7
    assert [o["who"] for o in out] == ["python"]
    assert out[0]["stdin"].strip() == "caf\u00e9 piped"


@pytest.fixture(params=KINDS)
def rig_without_rs(request, tmp_path) -> Rig:
    return Rig(tmp_path, request.param, with_rs=False)


def test_without_a_ds_rs_python_runs(rig_without_rs):
    code, out = rig_without_rs.run("spool", "ingest", rs_exit=0)
    assert code == 7
    assert [o["who"] for o in out] == ["python"]


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", "On"])
def test_ds_force_python_skips_ds_rs(rig, value):
    code, out = rig.run("spool", "ingest", rs_exit=0, DS_FORCE_PYTHON=value)
    assert code == 7
    assert [o["who"] for o in out] == ["python"]


@pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
def test_other_ds_force_python_values_do_not(rig, value):
    code, out = rig.run("spool", "ingest", rs_exit=0, DS_FORCE_PYTHON=value)
    assert code == 0
    assert [o["who"] for o in out] == ["rust"]


def test_ds_rs_bin_names_another_binary(rig, tmp_path):
    other = tmp_path / ("elsewhere-rs.exe" if WINDOWS else "elsewhere-rs")
    _write_stub(other, RS_STUB.replace("'rust'", "'other-rust'"))
    code, out = rig.run("spool", "ingest", rs_exit=0, DS_RS_BIN=str(other))
    assert code == 0
    assert [o["who"] for o in out] == ["other-rust"]


def test_the_codes_are_the_ones_the_python_router_treats_as_a_decline():
    from interfaces.cli import ds_route

    assert (si.RS_NOT_ROUTED, si.RS_TOO_OLD) == (ds_route.NOT_ROUTED, 2)
    assert set(ds_route.FALLBACK_CODES) == {si.RS_NOT_ROUTED, si.RS_TOO_OLD}
    assert si.FORCE_PYTHON_VALUES == ("1", "true", "yes", "on")


def test_the_launcher_still_pins_the_home_the_installer_looks_for(tmp_path, monkeypatch):
    """`_launcher_home` recognises a launcher's home by `--home "<h>"`; both legs carry it."""
    home = tmp_path / "home"
    text = si.launcher_content(home)
    assert text.count(f'--home "{home}"') == 2


@pytest.mark.skipif(WINDOWS or shutil.which("sh") is None, reason="needs a POSIX sh")
def test_the_posix_launcher_is_valid_sh(tmp_path):
    path = tmp_path / "ds"
    path.write_text(si.launcher_content(tmp_path / "home"), encoding="utf-8", newline="")
    assert subprocess.run(["sh", "-n", str(path)], capture_output=True).returncode == 0


# --- the checkout's own launchers (ds.cmd, ds.ps1 at the repository root) -------------


REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_STUB = (
    "import json, sys\n"
    "print(json.dumps({'who': 'python', 'argv': sys.argv[1:]}))\n"
    "sys.exit(7)\n"
)


@pytest.fixture(
    params=[
        pytest.param("ds.cmd", marks=pytest.mark.skipif(not WINDOWS, reason="Windows launcher")),
        pytest.param(
            "ds.ps1",
            marks=pytest.mark.skipif(
                not WINDOWS or _powershell() is None, reason="Windows launcher"
            ),
        ),
    ]
)
def checkout(request, tmp_path):
    """A copy of the checkout launcher beside a stub CLI and a stub ds-rs.exe."""
    name = request.param
    shutil.copy(REPO_ROOT / name, tmp_path / name)
    cli = tmp_path / "interfaces" / "cli"
    cli.mkdir(parents=True)
    (cli / "ds.py").write_text(CLI_STUB, encoding="utf-8")
    _write_stub(tmp_path / "ds-rs.exe", RS_STUB)

    def run(*args: str, rs_exit: int = 0, **env: str) -> tuple[int, list[dict]]:
        full = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("DS_", "STUB_", "DREAM_STUDIO"))
        }
        full.update(DS_PYTHON=sys.executable, STUB_RS_EXIT=str(rs_exit), **env)
        if name == "ds.cmd":
            cmd = [str(tmp_path / name), *args]
        else:
            ps = _powershell()
            assert ps is not None
            cmd = [
                ps,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(tmp_path / name),
                *args,
            ]
        proc = subprocess.run(
            cmd, env=full, capture_output=True, text=True, encoding="utf-8", timeout=120
        )
        return proc.returncode, [
            json.loads(x) for x in proc.stdout.splitlines() if x.startswith("{")
        ]

    return run


def test_the_checkout_launcher_tries_ds_rs_first(checkout):
    code, out = checkout("spool", "ingest", rs_exit=0)
    assert code == 0 and [o["who"] for o in out] == ["rust"]
    assert out[0]["argv"] == ["ds", "spool", "ingest"]


@pytest.mark.parametrize("declined", [78, 2])
def test_the_checkout_launcher_falls_back_to_python_with_its_source_root(checkout, declined):
    code, out = checkout("version", rs_exit=declined)
    assert code == 7 and [o["who"] for o in out] == ["python"]
    assert out[0]["argv"][0] == "--source-root" and out[0]["argv"][2:] == ["version"]


def test_the_checkout_launcher_honours_ds_force_python_and_ds_rs_bin(checkout, tmp_path):
    code, out = checkout("spool", "ingest", rs_exit=0, DS_FORCE_PYTHON="yes")
    assert code == 7 and [o["who"] for o in out] == ["python"]
    other = tmp_path / "other-rs.exe"
    _write_stub(other, RS_STUB.replace("'rust'", "'other-rust'"))
    code, out = checkout("spool", "ingest", rs_exit=0, DS_RS_BIN=str(other))
    assert code == 0 and [o["who"] for o in out] == ["other-rust"]
