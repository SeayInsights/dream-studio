"""An installed wheel runs `ds` with no checkout anywhere on its import path.

Measured 2026-10-15 on main 0a1f7673: a wheel built from a clean export carried none
of the runtime's data files (migrations, event schemas, packs.yaml, VERSION, the
canonical tree), left out the top-level `compat` module and the `config` package,
and an installed `ds --help` died with "No module named 'compat'". Every surface
therefore ran straight from the git checkout.

This builds the wheel from the TRACKED files only (what `git archive` of a commit
holds), installs it into a fresh venv outside the checkout, and drives it:

- every tracked runtime data file is in the wheel;
- `ds --help` and `ds validate` succeed through the installed console script;
- a brand-new database migrates to the latest schema from the installed migrations;
- no Dream Studio module is imported from the checkout and the checkout root is not on
  sys.path.

Third-party dependencies come from the running interpreter's site-packages through a
.pth line, which keeps the test offline and fast; the Dream Studio packages come ONLY
from the wheel.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DS_TOP_LEVEL = (
    "core",
    "runtime",
    "interfaces",
    "spool",
    "projections",
    "emitters",
    "canonical",
    "control",
    "shared",
    "guardrails",
    "integrations",
    "config",
)
#: Tracked files inside package directories that the wheel deliberately leaves out.
EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".rs")
EXCLUDED_NAMES = ("Cargo.toml", "Cargo.lock")

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None, reason="needs git to list the tracked files"
)


def _tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z"],
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    return [p for p in out.split("\0") if p]


def _scripts_dir(venv: Path) -> Path:
    return venv / ("Scripts" if os.name == "nt" else "bin")


def _venv_python(venv: Path) -> Path:
    return _scripts_dir(venv) / ("python.exe" if os.name == "nt" else "python")


def _isolated_env(tmp: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "DREAM_STUDIO"))}
    env.pop("DS_DREAM_STUDIO_HOME", None)
    env["DREAM_STUDIO_HOME"] = str(tmp / "home")
    env["DREAM_STUDIO_DB_PATH"] = str(tmp / "home" / "state" / "studio.db")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


@pytest.fixture(scope="module")
def installed(tmp_path_factory) -> dict:
    try:
        import setuptools  # noqa: F401
        import wheel  # noqa: F401
    except ImportError:  # pragma: no cover - requirements-dev.txt carries both
        pytest.skip("setuptools and wheel are needed to build offline")
    try:
        from importlib.metadata import distribution

        distribution("dream-studio")
        pytest.skip("dream-studio is installed in this interpreter; deps .pth would leak it")
    except Exception:
        pass

    tmp = tmp_path_factory.mktemp("wheel")
    src = tmp / "src"
    tracked = _tracked_files()
    for rel in tracked:
        source = REPO / rel
        if not source.is_file():
            continue
        dest = src / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)

    dist = tmp / "dist"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "--quiet",
            "--disable-pip-version-check",
            "-w",
            str(dist),
            str(src),
        ],
        check=True,
        cwd=tmp,
    )
    wheel_path = next(dist.glob("dream_studio-*.whl"))

    venv = tmp / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    py = _venv_python(venv)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "--python",
            str(py),
            "install",
            "--no-deps",
            "--quiet",
            "--disable-pip-version-check",
            str(wheel_path),
        ],
        check=True,
        cwd=tmp,
    )
    site = Path(
        subprocess.run(
            [str(py), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.strip()
    )
    # Third-party deps only: the running interpreter's site-packages.
    (site / "_ds_test_deps.pth").write_text(
        sysconfig.get_paths()["purelib"] + "\n", encoding="utf-8"
    )
    return {"tmp": tmp, "wheel": wheel_path, "venv": venv, "py": py, "tracked": tracked}


def test_wheel_carries_every_runtime_data_file(installed):
    sys.path.insert(0, str(REPO))
    try:
        from setup import shipped_root_data
    finally:
        sys.path.remove(str(REPO))

    names = set(zipfile.ZipFile(installed["wheel"]).namelist())
    expected = [
        rel
        for rel in installed["tracked"]
        if rel.split("/", 1)[0] in DS_TOP_LEVEL
        and "/" in rel
        and not rel.endswith(EXCLUDED_SUFFIXES)
        and rel.rsplit("/", 1)[-1] not in EXCLUDED_NAMES
        and "/tests/" not in f"/{rel}"  # test packages stay out of the wheel
        and not rel.startswith(("canonical/skills/", "canonical/agents/"))
    ]
    expected += shipped_root_data(str(REPO))
    expected.append("compat.py")
    missing = sorted(rel for rel in expected if rel not in names)
    shipped_tests = sorted(n for n in names if "/tests/" in f"/{n}")
    assert not shipped_tests, f"test packages shipped in the wheel: {shipped_tests[:5]}"
    assert not missing, f"{len(missing)} runtime files missing from the wheel: {missing[:20]}"
    for must in (
        "core/event_store/migrations/.released_version",
        "docs/canonical/event_taxonomy_v1.json",
        "docs/canonical/canonical_event_v1_schema.json",
        "VERSION",
        "config/__init__.py",
    ):
        assert must in names
    assert "packs.yaml" not in names
    assert not any(n.startswith(("canonical/skills/", "canonical/agents/")) for n in names)
    assert not any(n.startswith("runtime/hooks/enforce-native/target/") for n in names)


def test_installed_mcp_reports_studio_version_without_marketplace_plugin(installed):
    tmp = installed["tmp"]
    env = _isolated_env(tmp)
    env["CLAUDE_PLUGIN_ROOT"] = str(tmp / "missing-plugin")
    result = subprocess.run(
        [
            str(installed["py"]),
            "-c",
            "from integrations.mcp.server import _server_version; print(_server_version())",
        ],
        cwd=tmp,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    assert result.stdout.strip() == (REPO / "VERSION").read_text(encoding="utf-8").strip()


def test_installed_ds_help_runs(installed):
    ds = _scripts_dir(installed["venv"]) / ("ds.exe" if os.name == "nt" else "ds")
    proc = subprocess.run(
        [str(ds), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=installed["tmp"],
        env=_isolated_env(installed["tmp"]),
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "Dream Studio global command" in proc.stdout


PROBE = r"""
import io, json, sys, contextlib
from pathlib import Path
from interfaces.cli.ds import main
from core.config.paths import code_root
from core.config.sqlite_bootstrap import bootstrap_database, latest_migration_version

out = io.StringIO()
with contextlib.redirect_stdout(out):
    validate_rc = main(["validate"])
fresh = Path(sys.argv[1])
version = bootstrap_database(fresh)
ds_files = sorted(
    getattr(m, "__file__", None) or ""
    for name, m in list(sys.modules.items())
    if name.split(".")[0] in json.loads(sys.argv[2])
)
print(json.dumps({
    "validate_rc": validate_rc,
    "validate": json.loads(out.getvalue()),
    "version": version,
    "latest": latest_migration_version(),
    "sys_path": sys.path,
    "ds_files": ds_files,
    "code_root": str(code_root()),
}))
"""


def test_installed_validate_and_fresh_migration_never_touch_the_checkout(installed):
    tmp = installed["tmp"]
    fresh = tmp / "fresh" / "studio.db"
    proc = subprocess.run(
        [str(installed["py"]), "-c", PROBE, str(fresh), json.dumps(DS_TOP_LEVEL)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp,
        env=_isolated_env(tmp),
        timeout=600,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    report = json.loads(proc.stdout.strip().splitlines()[-1])

    assert report["validate_rc"] == 0
    assert report["validate"]["module_profile_errors"] == []
    assert report["latest"] > 0
    assert report["version"] == report["latest"]

    repo = str(REPO.resolve()).lower()
    venv = str(installed["venv"].resolve()).lower()
    assert Path(report["code_root"]).resolve().is_relative_to(installed["venv"].resolve())
    assert repo not in {str(Path(p).resolve()).lower() for p in report["sys_path"] if p}
    assert report["ds_files"], "probe imported no Dream Studio module"
    leaked = [f for f in report["ds_files"] if f and not f.lower().startswith(venv)]
    assert not leaked, f"modules loaded from outside the installed app: {leaked[:10]}"


HOOK_PROBE = r"""
import io, json, runpy, sys
module, event, payload, top = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
sys.argv = [module] + ([event] if event else [])
sys.stdin = io.StringIO(payload)
captured, real = io.StringIO(), sys.stdout
sys.stdout = captured
code = 0
try:
    runpy.run_module(module, run_name="__main__", alter_sys=True)
except SystemExit as exc:
    code = exc.code or 0
finally:
    sys.stdout = real
files = sorted(
    getattr(m, "__file__", None) or ""
    for name, m in list(sys.modules.items())
    if name.split(".")[0] in top
)
print(json.dumps({"code": code, "files": files, "sys_path": sys.path}))
"""


INSTALL_PROBE = r"""
import json, sys
from pathlib import Path
from unittest.mock import patch
from integrations.installer.claude_code import ClaudeCodeInstaller
root, home, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
with patch(
    "integrations.installer.claude_code_launcher._write_path_to_profile",
    return_value={"profile": "x", "action": "skipped"},
):
    r = ClaudeCodeInstaller(root, "user", ds_home=home, hook_mode=mode).install("execute")
print(json.dumps({"ok": r.get("ok"), "hook_mode": r.get("hook_mode")}))
"""


ROUTES_PROBE = r"""
import json, sys
from fastapi.testclient import TestClient
import projections.api.main as m
from core.config.paths import code_root, plugin_root
from integrations.compiler.claude_code import compile_pack

def _plugin_root_is_code_root():
    try:
        return plugin_root() == code_root()
    except RuntimeError:
        return False


client = TestClient(m.app, raise_server_exceptions=False)
routes = {}
for r in m.app.routes:
    methods = getattr(r, "methods", None) or set()
    path = getattr(r, "path", "")
    if "GET" not in methods or "{" in path or path.startswith(("/docs", "/redoc", "/openapi")):
        continue
    routes[path] = client.get(path).status_code
print(json.dumps({
    "routes": routes,
    "claude_md": compile_pack(None)["files"]["CLAUDE.md"],
    "plugin_root_is_code_root": _plugin_root_is_code_root(),
}))
"""


def _surface(tmp: Path, name: str, cmd: list[str], cwd: Path, extra_env: dict) -> dict:
    import shutil as _shutil

    home = tmp / f"surface-{name}"
    (home / "state").mkdir(parents=True, exist_ok=True)
    _shutil.copy2(tmp / "surface-seed.db", home / "state" / "studio.db")
    env = _isolated_env(tmp)
    env["DREAM_STUDIO_HOME"] = str(home)
    env["DREAM_STUDIO_DB_PATH"] = str(home / "state" / "studio.db")
    env.update(extra_env)
    proc = subprocess.run(
        cmd + ["-c", ROUTES_PROBE],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        env=env,
        timeout=900,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_the_installed_doctor_writes_nothing_in_an_installed_home(installed):
    """Plain `ds doctor` run by the installed app, against an installed home whose closed
    WAL authority has no -wal/-shm, leaves the home byte-identical."""
    tmp = installed["tmp"]
    home = tmp / "doctor-home"
    db = home / "state" / "studio.db"
    env = {**_isolated_env(tmp), "DREAM_STUDIO_HOME": str(home), "DREAM_STUDIO_DB_PATH": str(db)}
    env["CLAUDE_CONFIG_DIR"] = str(tmp / "doctor-claude")
    boot = subprocess.run(
        [
            str(installed["py"]),
            "-I",
            "-c",
            "import sys; from core.config.sqlite_bootstrap import bootstrap_database, "
            "shipped_released_version; bootstrap_database(sys.argv[1], "
            "target_version=shipped_released_version())",
            str(db),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=tmp,
        env=env,
        timeout=600,
    )
    assert boot.returncode == 0, boot.stderr[-1500:]
    (home / "state" / "installed-version").write_text("0.1.0 " + "a" * 40 + "\n", encoding="utf-8")
    assert not [p for p in (home / "state").iterdir() if p.name.startswith("studio.db-")]

    def snap():
        return {
            str(p): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in home.rglob("*")
            if p.is_file()
        }

    before = snap()
    proc = subprocess.run(
        [str(installed["py"]), "-I", "-m", "interfaces.cli.ds", "--home", str(home), "doctor"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=tmp,
        env=env,
        timeout=900,
    )
    after = snap()
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    assert not changed, f"the installed doctor wrote: {changed}\n{proc.stderr[-1500:]}"


SUPPORT_INSTALL_PROBE = r"""
import json, sys
from pathlib import Path
from integrations.installer.claude_code import ClaudeCodeInstaller
from core.config.paths import code_root

config_root, home = Path(sys.argv[1]), Path(sys.argv[2])
config_root.mkdir(parents=True, exist_ok=True)
installer = ClaudeCodeInstaller(config_root, "user", ds_home=home, hook_mode="module")
installer.install("execute")
print(json.dumps({"code_root": str(code_root())}))
"""
