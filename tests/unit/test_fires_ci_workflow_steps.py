"""Fires-tests for the `run:` steps of `.github/workflows/*.yml` that decide something themselves.

A workflow step is a guard when its shell text refuses (a `grep` that must match, a `test` that must
hold, a version pattern, a hash comparison) or when it hands a verdict on to a command that this
repository owns. The step cannot be run by GitHub from here, so each test below takes the step's own
`run:` text from the YAML, with the `${{ ... }}` expressions filled in, and runs that text with
`bash -eo pipefail`, which is how Actions runs a `shell: bash` step, over a planted input in a
temporary directory:

* a third-party tool the step calls (`cargo`) is replaced by a script on `PATH` that prints the
  planted answer, because the guard under test is the shell text that reads it;
* the text itself is never copied into a test, so a step edited into something that cannot fail
  (a dropped `grep`, `|| true`, `exit 0`) stops refusing the plant and the test fails.

Steps that are only a toolchain, an install, an artifact or a cargo pass are the tool's own verdict
and are not guards (`canonical/policies/guard-fires-tests.yaml` names them in the gate test).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"


def _bash() -> str | None:
    """A bash that can run the step text: found on PATH, and able to run a script in a directory."""
    found = shutil.which("bash")
    if not found:
        return None
    try:
        probe = subprocess.run(
            [found, "-c", "echo ready; command -v git >/dev/null && echo git"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return found if probe.stdout.split() == ["ready", "git"] else None


BASH = _bash()
needs_bash = pytest.mark.skipif(BASH is None, reason="bash with git is not on PATH")


def step_text(workflow: str, job: str, name: str, expressions: dict[str, str] | None = None) -> str:
    """The `run:` text of the step called ``name``, with each `${{ key }}` replaced.

    ``expressions`` maps an expression (`github.event_name`) to its value. An expression left
    unfilled is an error: the test would be running text that the runner would have rewritten.
    """
    document = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    steps = [s for s in document["jobs"][job]["steps"] if s.get("name") == name and "run" in s]
    assert len(steps) == 1, f"{workflow}:{job}: no single step named {name!r}"
    text = steps[0]["run"]
    mapping = expressions or {}

    def fill(match: re.Match) -> str:
        key = match.group(1).strip()
        if key not in mapping:
            raise AssertionError(f"{workflow}:{name}: expression {key!r} has no value in the test")
        return mapping[key]

    return re.sub(r"\$\{\{(.*?)\}\}", fill, text)


def _tool_dir(tmp_path: Path, **tools: str) -> Path:
    """A directory of one-line shell scripts, one per tool name, for the front of PATH."""
    bin_dir = tmp_path / "toolbin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in tools.items():
        script = bin_dir / name
        script.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8", newline="\n")
        script.chmod(0o755)
    return bin_dir


def _python_shim() -> str:
    return f'exec "{Path(sys.executable).as_posix()}" "$@"'


def run_step(
    text: str, *, cwd: Path, tool_dir: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    """Run step text the way Actions runs `shell: bash`."""
    assert BASH is not None
    base = {k: v for k, v in os.environ.items() if not k.startswith(("DS_", "DREAM_STUDIO_"))}
    for name in [n for n in base if n.startswith("GIT_")]:
        del base[name]
    if tool_dir is not None:
        base["PATH"] = str(tool_dir) + os.pathsep + base.get("PATH", "")
    base.update(env or {})
    return subprocess.run(
        [BASH, "-eo", "pipefail", "-c", text],
        cwd=cwd,
        env=base,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )


def _write(root: Path, relative: str, text: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


PASSING = "def test_ok():\n    assert True\n"
FAILING = "def test_planted():\n    assert 1 == 2\n"


# --- ci.yml: Run core harness and eval tests ----------------------------------------------------


def _step_refuses_a_failing_target(step_name: str, tmp_path: Path) -> None:
    text = step_text("ci.yml", "pr-smoke", step_name)
    targets = [t for t in text.split() if t.startswith("tests/")]
    assert len(targets) >= 4, f"the step no longer names its targets: {text!r}"
    _write(tmp_path, "pytest.ini", "[pytest]\n")  # a rootdir of its own
    for target in targets:
        _write(
            tmp_path,
            target if target.endswith(".py") else f"{target.rstrip('/')}/test_target.py",
            PASSING,
        )
    tools = _tool_dir(tmp_path, python=_python_shim())
    done = run_step(text, cwd=tmp_path, tool_dir=tools)
    assert done.returncode == 0, done.stdout + done.stderr

    broken = next(t for t in targets if t.endswith(".py"))
    _write(tmp_path, broken, FAILING)
    done = run_step(text, cwd=tmp_path, tool_dir=tools)
    assert done.returncode != 0, done.stdout + done.stderr
    assert Path(broken).name in done.stdout and "test_planted" in done.stdout


@needs_bash
def test_pr_smoke_harness_step_exits_nonzero_for_a_failing_test_among_its_targets(tmp_path):
    _step_refuses_a_failing_target("Run core harness and eval tests", tmp_path)


@needs_bash
def test_pr_smoke_fires_step_exits_nonzero_for_a_failing_fires_test_among_its_targets(tmp_path):
    _step_refuses_a_failing_target("Run the tests that prove each guard fires", tmp_path)


@needs_bash
def test_pr_smoke_python_inventory_step_exits_nonzero_for_a_python_file_no_rule_classifies(
    tmp_path,
):
    """The step is `python -m core.gates.python_inventory`. The shim stands in for `python` only
    to point the gate at a scratch repository; it refuses any other arguments, so a step that
    dropped the module or added `--write` would exit 64 and fail this test's message check."""
    text = step_text("ci.yml", "pr-smoke", "Python inventory gate")
    repo_root = Path(__file__).resolve().parents[2]
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    _write(scratch, "planted_toplevel_tool.py", "x = 1\n")
    for args in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", *args], cwd=scratch, capture_output=True, check=True, timeout=120)
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(repo_root)!r})\n"
        "from pathlib import Path\n"
        "from core.gates import python_inventory as pi\n"
        f"pi.problems.__defaults__ = (Path({str(scratch)!r}),)\n"
        "sys.exit(pi.main([]))\n",
        encoding="utf-8",
    )
    shim = (
        '[ "$*" = "-m core.gates.python_inventory" ] || { echo "unexpected arguments: $*" >&2; exit 64; }\n'
        f'exec "{Path(sys.executable).as_posix()}" "{driver.as_posix()}"'
    )
    tools = _tool_dir(tmp_path, python=shim)
    done = run_step(text, cwd=tmp_path, tool_dir=tools)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "planted_toplevel_tool.py" in done.stderr


# --- rust.yml: Python harness against the ds-rs binary ------------------------------------------


@needs_bash
def test_rust_harness_step_exits_nonzero_for_a_failing_install_check(tmp_path):
    text = step_text(
        "rust.yml",
        "ds-store",
        "Python harness against the ds-rs binary",
        {"github.event_name": "pull_request"},
    )
    targets = [t for t in text.split() if t.startswith("tests/install_checks/")]
    assert len(targets) >= 5, f"the step no longer names its targets: {text!r}"
    _write(tmp_path, "pytest.ini", "[pytest]\nmarkers =\n    install_check: planted\n")
    for target in targets:
        _write(tmp_path, target, "import pytest\n\n\n@pytest.mark.install_check\n" + PASSING)
    tools = _tool_dir(tmp_path, python=_python_shim())
    done = run_step(text, cwd=tmp_path, tool_dir=tools)
    assert done.returncode == 0, done.stdout + done.stderr

    _write(
        tmp_path,
        targets[2],
        "import pytest\n\n\n@pytest.mark.install_check\n" + FAILING,
    )
    done = run_step(text, cwd=tmp_path, tool_dir=tools)
    assert done.returncode != 0, done.stdout + done.stderr
    assert Path(targets[2]).name in done.stdout


# --- rust.yml: Test (the parity test must run, not skip) ----------------------------------------


@needs_bash
def test_rust_test_step_exits_nonzero_when_cargo_reports_the_parity_test_skipped(tmp_path):
    text = step_text("rust.yml", "ds-store", "Test")
    ran = _tool_dir(tmp_path, cargo='echo "test parity ... ok"; echo "test result: ok. 1 passed"')
    done = run_step(text, cwd=tmp_path, tool_dir=ran)
    assert done.returncode == 0, done.stdout + done.stderr

    # cargo itself exits 0: only the step's own grep can see that the parity test did not run.
    skipped = _tool_dir(tmp_path, cargo='echo "skipped: no python for the parity test"; exit 0')
    done = run_step(text, cwd=tmp_path, tool_dir=skipped)
    assert done.returncode != 0, done.stdout + done.stderr
    assert "the parity test skipped; CI must run it" in done.stderr


# --- rust.yml: Kernel dependency policy ---------------------------------------------------------

_cargo_available = shutil.which("cargo") is not None


@pytest.mark.skipif(
    not _cargo_available, reason="cargo is not installed; the Rust workflow runs it"
)
def test_rust_kernel_dependency_step_exits_one_for_a_kernel_module_using_another_crate(tmp_path):
    command = step_text("rust.yml", "ds-store", "Kernel dependency policy").split()
    assert command == ["python", "-m", "core.gates.kernel_dependencies"], command

    rust = tmp_path / "rust"
    shutil.copytree(REPO / "rust", rust, ignore=shutil.ignore_patterns("target", ".git"))
    egress = rust / "ds-native" / "src" / "egress.rs"
    egress.write_text(
        egress.read_text(encoding="utf-8") + "\nfn leak() { sha2::Sha256::new(); }\n",
        encoding="utf-8",
        newline="\n",
    )
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    done = subprocess.run(
        [sys.executable, *command[1:], "--rust-dir", str(rust)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        check=False,
    )
    assert done.returncode == 1, done.stdout + done.stderr
    assert "kernel module src/egress.rs uses 'sha2'" in done.stderr, done.stderr


# --- release.yml: Resolve release version + date ------------------------------------------------


@needs_bash
def test_release_version_step_exits_nonzero_for_a_version_that_is_not_semver(tmp_path):
    text = step_text("release.yml", "release", "Resolve release version + date")
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    for version in ("1.2", "v1.2.3", "1.2.3-rc1", "", "1.2.3; echo x"):
        env = {"INPUT_VERSION": version, "GITHUB_OUTPUT": str(output)}
        done = run_step(text, cwd=tmp_path, env=env)
        assert done.returncode != 0, (version, done.stdout + done.stderr)
        assert "version must be MAJOR.MINOR.PATCH" in done.stderr, version
        assert output.read_text(encoding="utf-8") == "", "a refused version must publish nothing"

    env = {"INPUT_VERSION": "1.2.3", "GITHUB_OUTPUT": str(output)}
    done = run_step(text, cwd=tmp_path, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "version=1.2.3" in output.read_text(encoding="utf-8")


# --- kernel-spark.yml: Reject prover escapes ----------------------------------------------------


def _spark_copy(tmp_path: Path) -> Path:
    shutil.copytree(
        REPO / "kernel" / "spark",
        tmp_path / "kernel" / "spark",
        ignore=shutil.ignore_patterns("obj", "lib", "bin", "gnatprove", "__pycache__"),
    )
    return tmp_path


@needs_bash
def test_prover_escape_step_exits_nonzero_for_a_planted_escape_and_for_a_blinded_fixture(tmp_path):
    text = step_text(
        "kernel-spark.yml",
        "spark",
        "Reject prover escapes (and prove the checker catches each one)",
    )
    assert "--self-test" in text, "CI no longer runs the checker's self-test"
    root = _spark_copy(tmp_path)
    tools = _tool_dir(tmp_path, python=_python_shim())
    done = run_step(text, cwd=root, tool_dir=tools)
    assert done.returncode == 0, done.stdout + done.stderr

    # An escape planted in the proved core: the self-test runs the real gate over the shipped sources.
    unit = root / "kernel" / "spark" / "src" / "event_gate.adb"
    original = unit.read_bytes()
    unit.write_bytes(original + b"\npragma Assume (True);\n")
    done = run_step(text, cwd=root, tool_dir=tools)
    assert done.returncode != 0, done.stdout + done.stderr
    assert "the shipped sources contain an escape" in done.stderr
    unit.write_bytes(original)

    # A checker that stopped seeing an escape: the fixture that must trigger `assume` is clean.
    fixture = root / "kernel" / "spark" / "escape_fixtures" / "bad_assume.adb"
    fixture.write_text(
        (root / "kernel" / "spark" / "escape_fixtures" / "good_clean.adb").read_text("utf-8"),
        encoding="utf-8",
        newline="\n",
    )
    done = run_step(text, cwd=root, tool_dir=tools)
    assert done.returncode != 0, done.stdout + done.stderr
    assert "bad_assume.adb: expected rule 'assume'" in done.stderr


# --- kernel-spark.yml: Fetch the pinned toolchain -----------------------------------------------


def _locked_archive(
    tmp_path: Path, name: str, *, sha: str | None = None, size: int | None = None
) -> Path:
    """A toolchain tree whose lock row and pre-fetched archive disagree as the arguments say."""
    root = tmp_path / name
    shutil.copytree(
        REPO / "kernel" / "spark",
        root / "kernel" / "spark",
        ignore=shutil.ignore_patterns("obj", "lib", "bin", "gnatprove", "__pycache__"),
    )
    payload = tmp_path / "payload"
    payload.mkdir(exist_ok=True)
    (payload / "marker.txt").write_text("toolchain\n", encoding="utf-8")
    archive = tmp_path / "fake-tool.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(payload / "marker.txt", arcname="marker.txt")
    data = archive.read_bytes()
    digest = sha or hashlib.sha256(data).hexdigest()
    rows = "".join(
        f"fake {platform} {digest} {size if size is not None else len(data)} "
        f"file:///nowhere/fake-tool.tar.gz\n"
        for platform in ("linux-x86_64", "macos-arm64", "windows-x86_64")
    )
    (root / "kernel" / "spark" / "toolchain.lock").write_text(rows, encoding="utf-8", newline="\n")
    cache = tmp_path / "runner-temp" / "spark-toolchain" / "download"
    cache.mkdir(parents=True, exist_ok=True)
    shutil.copy(archive, cache / "fake-tool.tar.gz")
    return root


@needs_bash
@pytest.mark.parametrize(
    "tampered, message",
    [
        pytest.param({"sha": "0" * 64}, "SHA-256 MISMATCH for fake", id="sha256"),
        pytest.param({"size": 1}, "SIZE MISMATCH for fake", id="size"),
    ],
)
def test_toolchain_fetch_step_exits_nonzero_for_an_archive_that_does_not_match_the_lock(
    tmp_path, tampered, message
):
    text = step_text(
        "kernel-spark.yml",
        "spark",
        "Fetch the pinned toolchain (SHA-256 and size verified before unpacking)",
    )
    env = {"RUNNER_TEMP": (tmp_path / "runner-temp").as_posix()}
    install = tmp_path / "runner-temp" / "spark-toolchain" / "install" / "fake"

    matching = _locked_archive(tmp_path, "matching")
    done = run_step(text, cwd=matching, env=env)
    if "unsupported platform" in done.stderr:
        pytest.skip("the pinned toolchain exists for no other platform than the three it names")
    assert done.returncode == 0, done.stdout + done.stderr
    assert (install / "marker.txt").is_file()
    shutil.rmtree(tmp_path / "runner-temp")

    planted = _locked_archive(tmp_path, "planted", **tampered)
    done = run_step(text, cwd=planted, env=env)
    assert done.returncode != 0, done.stdout + done.stderr
    assert message in done.stderr
    assert not install.exists(), "nothing may be unpacked from an archive that failed the check"


# --- kernel-spark.yml: Replay every vector through the linked core ------------------------------


@needs_bash
def test_vector_replay_step_exits_nonzero_when_the_replay_never_says_all_vectors_passed(tmp_path):
    text = step_text("kernel-spark.yml", "spark", "Replay every vector through the linked core")
    passed = _tool_dir(tmp_path, cargo='echo "replayed 122 events"; echo "ALL VECTORS PASSED"')
    done = run_step(text, cwd=tmp_path, tool_dir=passed)
    assert done.returncode == 0, done.stdout + done.stderr

    # The replay binary exits 0 yet reports a failed vector: only the grep can see it.
    silent = _tool_dir(
        tmp_path, cargo='echo "replayed 122 events"; echo "vector 17 FAILED"; exit 0'
    )
    done = run_step(text, cwd=tmp_path, tool_dir=silent)
    assert done.returncode != 0, done.stdout + done.stderr
    assert "vector 17 FAILED" in done.stdout


# --- kernel-spark.yml: Rust toolchain (pinned by RUSTUP_TOOLCHAIN) --------------------------------


@needs_bash
def test_spark_rust_toolchain_step_exits_nonzero_when_rustc_is_not_the_pinned_version(tmp_path):
    text = step_text("kernel-spark.yml", "spark", "Rust toolchain (pinned by RUSTUP_TOOLCHAIN)")
    pinned = "1.101.0"
    env = {"RUSTUP_TOOLCHAIN": pinned}

    def run(reported: str) -> subprocess.CompletedProcess:
        (tmp_path / reported).mkdir(exist_ok=True)
        tools = _tool_dir(
            tmp_path / reported,
            rustup="exit 0",
            rustc=f'echo "rustc {reported} (abcdef123 2026-01-01)"',
        )
        return run_step(text, cwd=tmp_path, tool_dir=tools, env=env)

    assert run(pinned).returncode == 0  # control: the pinned version passes
    done = run("1.100.0")
    assert done.returncode != 0, done.stdout + done.stderr


# --- kernel-spark.yml: The build left the tree unchanged ----------------------------------------


@needs_bash
def test_build_left_tree_step_exits_nonzero_when_the_build_rewrote_a_tracked_file(tmp_path):
    text = step_text("kernel-spark.yml", "spark", "The build left the tree unchanged")

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=tmp_path,
            capture_output=True,
            check=True,
            timeout=120,
        )

    git("init", "-q")
    _write(tmp_path, "tracked.txt", "as committed\n")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    assert run_step(text, cwd=tmp_path).returncode == 0

    _write(tmp_path, "tracked.txt", "rewritten by the build\n")
    done = run_step(text, cwd=tmp_path)
    assert done.returncode != 0, done.stdout + done.stderr
    assert "tracked.txt" in done.stdout
