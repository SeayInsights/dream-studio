"""Opt-in real WSL probe for the check boundary."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from core.verified_runs.check_runner import pytest_argv, run_check
from core.verified_runs.contract import Contract, Property
from core.verified_runs.isolation import IsolationError
from core.verified_runs.mutation import measure_effectiveness
from core.verified_runs.property_checks import run_properties
from core.verified_runs.protected_checks import IsolationUnavailable, preflight_isolation
from core.verified_runs.session import CheckSpec, TaskSpec, run_verified_task
from core.verified_runs.wsl_boundary import BOUNDARY_PROBE
from core.verified_runs.wsl_checks import (
    _MEMORY_LIMIT,
    _TASK_LIMIT,
    _bwrap,
    _linux_path,
    _resource_scope,
    _wsl,
    run_isolated_wsl,
)

pytestmark = [
    pytest.mark.install_check,
    pytest.mark.skipif(
        os.name != "nt" or os.environ.get("DS_RUN_WSL_REAL") != "1",
        reason="requires an operator-requested live WSL bubblewrap check",
    ),
]


def test_wsl_check_cannot_see_windows_mount_or_network(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "check.py").write_text(
        "from pathlib import Path\n"
        "import socket\n"
        "assert Path('/workspace/check.py').is_file()\n"
        "assert not Path('/mnt/c').exists()\n"
        "assert not Path('/etc/shadow').exists()\n"
        "try:\n"
        "    Path('/workspace/unwanted.txt').write_text('no')\n"
        "except OSError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('workspace is writable')\n"
        "with socket.socket() as connection:\n"
        "    assert connection.connect_ex(('1.1.1.1', 53)) != 0\n"
        "print('bounded')\n",
        encoding="utf-8",
    )
    result = run_isolated_wsl(source, ("python", "check.py"), timeout_s=30)
    assert result.exit_code == 0 and not result.timed_out, result.output_tail
    assert result.isolation == "wsl-bwrap-no-network"
    assert "bounded" in result.output_tail


def test_wsl_check_scope_enforces_memory_process_and_cpu_limits() -> None:
    script = (
        "from pathlib import Path\n"
        "p = Path('/proc/self/cgroup').read_text().strip().split(':')[-1]\n"
        "root = Path('/sys/fs/cgroup') / p.lstrip('/')\n"
        "for name in ('memory.max', 'memory.swap.max', 'pids.max', 'cpu.max'):\n"
        "    print((root / name).read_text().strip())\n"
    )
    result = subprocess.run(
        _wsl("Ubuntu", *_resource_scope(("/usr/bin/python3", "-c", script), 30)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    memory, swap, tasks, cpu = result.stdout.splitlines()
    assert memory == str(_MEMORY_LIMIT)
    assert swap == "0"
    assert tasks == str(_TASK_LIMIT)
    assert cpu.split() == ["200000", "100000"]


def test_wsl_check_retains_only_bounded_output(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    result = run_isolated_wsl(
        source,
        ("python", "-c", "print('x' * 2000000)"),
        timeout_s=30,
        max_output=1024,
    )
    assert result.exit_code == 0 and not result.timed_out, result.output_tail
    assert result.output_chars >= 2_000_000
    assert len(result.output_tail) == 1024


def test_boundary_rejects_drive_alias_under_linux_system_path() -> None:
    with tempfile.TemporaryDirectory(prefix="studio-wsl-alias-") as root:
        stage = _linux_path("Ubuntu", Path(root))
        args = _bwrap(stage, ("/usr/bin/python3", "-c", BOUNDARY_PROBE))
        marker = args.index("--")
        args.insert(marker, "--ro-bind")
        args.insert(marker + 1, stage)
        args.insert(marker + 2, "/usr/local/share")
        result = subprocess.run(
            _wsl("Ubuntu", *args),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    assert result.returncode != 0
    assert not result.stderr.strip(), result.stderr


def test_boundary_rejects_other_filesystems_under_linux_system_path() -> None:
    with tempfile.TemporaryDirectory(prefix="studio-wsl-nested-mount-") as root:
        stage = _linux_path("Ubuntu", Path(root))
        args = _bwrap(stage, ("/usr/bin/python3", "-c", BOUNDARY_PROBE))
        marker = args.index("--")
        args.insert(marker, "--ro-bind")
        args.insert(marker + 1, "/tmp")
        args.insert(marker + 2, "/usr/local/share")
        result = subprocess.run(
            _wsl("Ubuntu", *args),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    assert result.returncode != 0
    assert not result.stderr.strip(), result.stderr


def test_named_check_records_wsl_isolation(tmp_path: Path) -> None:
    preflight_isolation(backend="wsl", wsl_distro="Ubuntu")
    source = tmp_path / "repo"
    source.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=source, check=True)
    (source / "app.py").write_text("value = 1\n", encoding="utf-8")
    (source / "test_app.py").write_text(
        "from app import value\n\ndef test_value():\n    assert value == 1\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=source, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base"],
        cwd=source,
        check=True,
    )
    tree = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=source,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.strip()
    result = run_check(
        source,
        pytest_argv("test_app.py"),
        "unit",
        tree,
        isolated=True,
        check_backend="wsl",
    )
    assert result["passed"] is True and result["isolation"] == "wsl-bwrap-no-network"


def test_preflight_rejects_missing_project_test_dependency(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    (source / "test_dependency.py").write_text(
        "import definitely_missing_studio_test_dependency\n", encoding="utf-8"
    )
    with pytest.raises(IsolationUnavailable, match="missing Linux dependency"):
        preflight_isolation(backend="wsl", wsl_distro="Ubuntu", source=source)


@pytest.mark.parametrize(
    "broken_test",
    ["def test_broken(:\n", "from collections import definitely_missing_symbol\n"],
)
def test_preflight_allows_project_test_error_for_provider_repair(
    tmp_path: Path, broken_test: str
) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    (source / "test_broken.py").write_text(broken_test, encoding="utf-8")
    check = (("python", "-m", "pytest", "-q", "test_broken.py"), 30.0)
    preflight_isolation(backend="wsl", wsl_distro="Ubuntu", source=source, checks=[check])


def test_preflight_collects_existing_project_tests(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    (source / "test_ready.py").write_text("def test_ready():\n    assert True\n", encoding="utf-8")
    preflight_isolation(backend="wsl", wsl_distro="Ubuntu", source=source)


def test_preflight_rejects_dependency_imported_by_selected_test(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    (source / "test_runtime.py").write_text(
        "def test_runtime():\n    import definitely_missing_studio_test_dependency\n",
        encoding="utf-8",
    )
    check = (("python", "-m", "pytest", "-q", "test_runtime.py"), 30.0)
    with pytest.raises(IsolationUnavailable, match="selected check needs a missing"):
        preflight_isolation(backend="wsl", source=source, checks=[check])


def test_preflight_rejects_dependency_before_long_output(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    (source / "long_output_check.py").write_text(
        "import sys\n"
        "import traceback\n"
        "try:\n"
        "    import definitely_missing_studio_test_dependency\n"
        "except ModuleNotFoundError:\n"
        "    traceback.print_exc()\n"
        "    print('x' * 200000)\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    check = (("python", "long_output_check.py"), 30.0)
    with pytest.raises(IsolationUnavailable, match="missing Linux dependency") as failure:
        preflight_isolation(backend="wsl", source=source, checks=[check])
    assert "definitely_missing_studio_test_dependency" not in str(failure.value)


def test_wsl_output_observer_failure_stops_check(tmp_path: Path, caplog) -> None:
    source = tmp_path / "repo"
    source.mkdir()

    def broken_observer(_chunk: str) -> None:
        raise ValueError("private output")

    with pytest.raises(IsolationUnavailable, match="output observer failed") as failure:
        run_isolated_wsl(
            source,
            ("python", "-c", "print('check output')"),
            output_observer=broken_observer,
        )
    assert "private output" not in str(failure.value)
    assert "ValueError" in caplog.text
    assert "private output" not in caplog.text


@pytest.mark.parametrize(
    "argv",
    [
        ("definitely_missing_studio_check_command",),
        ("python", "-m", "definitely_missing_studio_check_module"),
    ],
)
def test_preflight_rejects_missing_selected_command(tmp_path: Path, argv: tuple[str, ...]) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    with pytest.raises(IsolationUnavailable, match="check command is unavailable"):
        preflight_isolation(backend="wsl", source=source, checks=[(argv, 15.0)])


def test_preflight_allows_selected_test_that_needs_code_repair(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    (source / "test_runtime.py").write_text(
        "def test_runtime():\n    assert False\n", encoding="utf-8"
    )
    check = (("python", "-m", "pytest", "-q", "test_runtime.py"), 30.0)
    preflight_isolation(backend="wsl", source=source, checks=[check])


def test_live_preflight_uses_clean_clone_before_provider(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=source, check=True)
    (source / "test_dependency.py").write_text(
        "def test_dependency():\n    import definitely_missing_studio_test_dependency\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "test_dependency.py"], cwd=source, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "base",
        ],
        cwd=source,
        check=True,
    )
    (source / ".env").write_text("operator-secret-sentinel", encoding="utf-8")

    class ForbiddenProvider:
        def run(self, *args, **kwargs):
            raise AssertionError("provider started before WSL dependency preflight")

    spec = TaskSpec(
        "fix test dependency",
        checks=[CheckSpec("dependency", tuple(pytest_argv("test_dependency.py")))],
        check_backend="wsl",
    )
    with pytest.raises(IsolationError, match="no attempt was started") as failure:
        run_verified_task(source, tmp_path / "home", spec, ForbiddenProvider(), run_id="r1")
    assert "operator-secret-sentinel" not in str(failure.value)
    assert not (tmp_path / "home" / "runs" / "r1").exists()
    assert not (tmp_path / "home" / "records" / "r1").exists()


def test_generated_property_and_mutation_checks_use_wsl(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=source, check=True)
    (source / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (source / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=source, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base"],
        cwd=source,
        check=True,
    )
    tree = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=source,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.strip()
    contract = Contract(
        "app.py::add",
        "add returns the sum of its inputs",
        (),
        (
            Property(
                "commutes",
                "addition is commutative",
                "equals",
                {"a": "integers()", "b": "integers()"},
                "b + a",
            ),
        ),
    )
    properties = run_properties(source, tree, contract, isolated=True, check_backend="wsl")
    assert not properties.gaps and properties.checks[0]["passed"] is True
    assert properties.checks[0]["isolation"] == "wsl-bwrap-no-network"
    mutation = measure_effectiveness(
        source,
        "app.py::add",
        ["test_app.py::test_add"],
        isolated=True,
        check_backend="wsl",
        limit=1,
    )
    assert mutation.status == "effective" and mutation.killed == 1, mutation.detail
