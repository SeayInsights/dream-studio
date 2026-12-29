"""The SPARK core is built, replayed and proved in CI on Linux and on ARM64 macOS, with nothing soft.

The optional component is adopted only while ``.github/workflows/kernel-spark.yml`` passes on an
x86_64 Linux runner and on an Apple-silicon runner. These tests read the workflow, the toolchain
lock and the project files and fail when a step that makes that evidence is dropped, made
non-blocking, or pointed at something that is not the pinned toolchain. They do not run Ada: the
workflow does.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "kernel-spark.yml"
SPARK = REPO / "kernel" / "spark"
CRATE = REPO / "rust" / "ds-kernel-spark"


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def job(workflow: dict) -> dict:
    return workflow["jobs"]["spark"]


def _runs(job: dict) -> list[str]:
    return [step["run"] for step in job["steps"] if "run" in step]


def _step(job: dict, needle: str) -> dict:
    found = [s for s in job["steps"] if needle in s.get("run", "")]
    assert found, f"no step runs {needle!r}"
    return found[0]


def _triggers(workflow: dict) -> dict:
    # PyYAML reads the key `on` as the boolean True.
    return workflow.get("on") or workflow[True]


def test_spark_job_runs_build_all_with_the_pinned_toolchain(workflow: dict, job: dict):
    assert any(
        os_.startswith("ubuntu-") and "arm" not in os_ for os_ in job["strategy"]["matrix"]["os"]
    )
    assert job["strategy"]["fail-fast"] is False, "a macOS failure must not hide the Linux result"

    # The toolchain comes from the lock, checked by size and hash before it is unpacked.
    fetch = _step(job, "fetch_toolchain.sh")
    assert "toolchain.lock" not in fetch["run"], "the script reads the lock itself"
    fetch_script = (SPARK / "fetch_toolchain.sh").read_text(encoding="utf-8")
    assert "SIZE MISMATCH" in fetch_script and "SHA-256 MISMATCH" in fetch_script
    assert fetch_script.index("SHA-256 MISMATCH") < fetch_script.index("-xzf")

    # The build step is `build.sh all`, with the toolchain directory, and cannot fail softly.
    build = _step(job, "kernel/spark/build.sh all")
    assert "SPARK_TOOLCHAIN" in build["env"]
    for step in job["steps"]:
        assert step.get("continue-on-error") is not True, step
    assert job.get("continue-on-error") is not True

    # `all` is the escape check, the replay, the library, the proof and the mutation, in that order.
    script = (SPARK / "build.sh").read_text(encoding="utf-8")
    assert "all)   cmd_check; cmd_build; cmd_test; cmd_lib; cmd_prove; cmd_mutate" in script
    # The proof fails the step on any unproved check (the whole library, core and ABI layer).
    prove = script[script.index("cmd_prove()") :].split("}", 1)[0]
    assert "-P spark_core_lib.gpr" in prove
    assert "--checks-as-errors=on" in prove
    assert "set -euo pipefail" in script

    # A change to the core, the crate or this workflow runs it, on a pull request as well as on main.
    triggers = _triggers(workflow)
    for event in ("pull_request", "push"):
        paths = triggers[event]["paths"]
        assert {
            "kernel/spark/**",
            "rust/ds-kernel-spark/**",
            ".github/workflows/kernel-spark.yml",
        } <= set(paths)


def test_macos_job_runs_the_ada_feature_tests(job: dict):
    runners = job["strategy"]["matrix"]["os"]
    # macos-14 and later (without -intel) are Apple silicon; macos-13 and every -intel runner are x86_64.
    arm_macs = [r for r in runners if re.fullmatch(r"macos-(1[4-9]|[2-9]\d)", r)]
    assert arm_macs, f"no Apple-silicon macOS runner in {runners}"
    assert not any(r.endswith("-intel") for r in runners)
    assert "macos-latest" not in runners, "pin the runner: latest moves under the evidence"

    # The same steps run on every runner of the matrix, so the macOS job has all of them.
    cargo = _step(job, "cargo test --release --locked --features ada")
    assert "DS_SPARK_TOOLCHAIN" in cargo["env"]
    assert cargo["working-directory"] == "rust/ds-kernel-spark"
    assert "if" not in cargo, "the linked tests run on every runner, not only on one"
    replay = _step(job, "--bin replay")
    assert "ALL VECTORS PASSED" in replay["run"]
    threads = _step(job, "unserialised_threads_hazard")
    assert "for i in" in threads["run"]

    # The GNAT driver on macOS needs the SDK path, set only there.
    sdk = _step(job, "xcrun --show-sdk-path")
    assert sdk["if"] == "runner.os == 'macOS'"


def test_the_toolchain_lock_pins_every_tool_for_both_ci_platforms():
    rows = [
        line.split()
        for line in (SPARK / "toolchain.lock").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert all(len(r) == 5 for r in rows), rows
    seen = {(name, platform) for name, platform, *_ in rows}
    for platform in ("linux-x86_64", "macos-arm64"):
        for tool in ("gnat", "gnatprove", "gprbuild"):
            assert (tool, platform) in seen, f"{tool} is not pinned for {platform}"
    for name, platform, sha, size, url in rows:
        assert re.fullmatch(r"[0-9a-f]{64}", sha), (name, platform)
        assert int(size) > 10_000_000
        assert url.startswith("https://github.com/alire-project/GNAT-FSF-builds/releases/download/")
        # the file name carries the platform it is for
        wanted = {
            "linux-x86_64": "x86_64-linux",
            "macos-arm64": "aarch64-darwin",
            "windows-x86_64": "x86_64-windows64",
        }
        assert wanted[platform] in url.rsplit("/", 1)[1], (name, platform, url)
    versions = {
        name: set(re.findall(r"-(\d+\.\d+\.\d+-\d+)\.tar\.gz", url)) for name, _, _, _, url in rows
    }
    assert all(
        len(v) == 1 for v in versions.values()
    ), "one release of each tool for every platform"


@pytest.mark.parametrize("gpr", ["spark_core.gpr", "spark_core_lib.gpr"])
def test_the_core_is_built_and_proved_with_no_secondary_stack(gpr: str):
    """The compiler, not a convention, rejects a function that returns an unconstrained String."""
    adc = (SPARK / "restrictions.adc").read_text(encoding="utf-8")
    code = "\n".join(line for line in adc.splitlines() if not line.lstrip().startswith("--"))
    assert code.strip() == "pragma Restrictions (No_Secondary_Stack);"
    text = (SPARK / gpr).read_text(encoding="utf-8")
    assert "restrictions.adc" in text
    if gpr == "spark_core.gpr":
        # on by default (proof); off only for the Text_IO replay driver, by the one switch build.sh sets
        assert 'external ("SPARK_NO_SECONDARY_STACK", "on")' in text
        script = (SPARK / "build.sh").read_text(encoding="utf-8")
        assert (
            script.count("-XSPARK_NO_SECONDARY_STACK=off") == 2
        )  # the driver, and the mutated copy of it
    # A cheap second look at the same thing, so a reader sees it fail in a diff: no function of the
    # core or its ABI layer is declared to return an unconstrained String.
    for source in [*(SPARK / "src").iterdir(), *(SPARK / "capi").glob("*.ad?")]:
        code = "\n".join(
            line.split("--", 1)[0] for line in source.read_text(encoding="utf-8").splitlines()
        )
        assert not re.search(r"\breturn\s+String\b", code, re.I), source.name


def test_the_rust_wrapper_takes_no_lock():
    """Calling the core from threads is safe because the core is, so the wrapper holds no mutex."""
    lib = (CRATE / "src" / "lib.rs").read_text(encoding="utf-8")
    assert "Mutex" not in lib and "LOCK" not in lib
    abi = (CRATE / "tests" / "abi.rs").read_text(encoding="utf-8")
    assert "fn unserialised_threads_hazard" in abi
    assert "#[ignore]" not in abi, "the threads test must run in CI"
    assert "fn vectors_replay_through_the_json_conversion" in abi
