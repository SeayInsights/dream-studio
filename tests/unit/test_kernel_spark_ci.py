"""The SPARK core is built, replayed and proved in CI on Linux and on ARM64 macOS, with nothing soft.

The optional component is adopted only while ``.github/workflows/kernel-spark.yml`` passes on an
x86_64 Linux runner and on an Apple-silicon runner. These tests read the workflow, the toolchain
lock and the project files and fail when a step that makes that evidence is dropped, made
non-blocking, or pointed at something that is not the pinned toolchain. They do not run Ada: the
workflow does.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "kernel-spark.yml"
SPARK = REPO / "kernel" / "spark"
CRATE = REPO / "rust" / "ds-kernel-spark"
DOC = REPO / "docs" / "architecture" / "kernel-language-split.md"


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


def _k1_section() -> str:
    """The K1 decision section of the architecture document, whitespace collapsed."""
    text = DOC.read_text(encoding="utf-8")
    start = text.index("## The K1 decision")
    end = text.find("\n## ", start + 1)
    return " ".join(text[start : end if end != -1 else len(text)].split())


def _path_filters(triggers: dict) -> list[str]:
    """Every trigger that narrows the workflow by path, as `event.key`."""
    return [
        f"{event}.{key}"
        for event, config in triggers.items()
        if isinstance(config, dict)
        for key in ("paths", "paths-ignore")
        if key in config
    ]


def test_spark_jobs_trigger_on_every_path_that_can_break_them(workflow: dict, job: dict):
    """No path filter: what the jobs build is the repository on a runner, not two directories.

    The first version ran only for kernel/spark, rust/ds-kernel-spark and the workflow file, so a
    change anywhere else that broke the build was not seen, and a path-filtered workflow cannot
    be a required check either (a skipped one stays pending and blocks the merge).
    """
    triggers = _triggers(workflow)
    assert {"pull_request", "push"} <= set(triggers)
    assert triggers["pull_request"]["branches"] == ["main"]
    assert triggers["push"]["branches"] == ["main"]
    assert _path_filters(triggers) == [], "a path filter hides the changes that break the build"
    assert "if" not in job, "a job-level condition is a path filter by another name"
    # the checker sees what it is for: the old trigger, and an ignore list, are both found
    old = {"pull_request": {"branches": ["main"], "paths": ["kernel/spark/**"]}}
    assert _path_filters(old) == ["pull_request.paths"]
    assert _path_filters({"push": {"paths-ignore": ["docs/**"]}}) == ["push.paths-ignore"]

    # The document says which of the two the jobs are, and says the same thing everywhere.
    section = _k1_section()
    answer = re.search(r"\*\*Required check: (yes|no)\b", section)
    assert answer, "the architecture document must say whether the spark jobs are required"
    assert ("advisory" in section) == (answer.group(1) == "no")
    assert "no path filter" in section

    # Windows is not in the matrix, and the document calls its build unsupported rather than
    # leaving a reader to infer it from a missing job.
    assert not any("windows" in os_ for os_ in job["strategy"]["matrix"]["os"])
    assert "The Windows build is unsupported" in section
    assert "LNK4078" in section and "LNK4254" in section


def test_the_linked_crate_toolchain_is_pinned_and_timings_name_their_run(workflow: dict, job: dict):
    """The Rust compiler is a release, not `stable`; a timing names the run it was read from."""
    pin = workflow["env"]["RUSTUP_TOOLCHAIN"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", pin), f"{pin!r} is not a release"
    steps = job["steps"]
    assert "RUSTUP_TOOLCHAIN" not in job.get("env", {})
    assert not any("RUSTUP_TOOLCHAIN" in step.get("env", {}) for step in steps)

    install = next(i for i, s in enumerate(steps) if "rustup toolchain install" in s.get("run", ""))
    script = steps[install]["run"]
    assert '"$RUSTUP_TOOLCHAIN"' in script
    assert (
        'rustc --version | grep -F "rustc $RUSTUP_TOOLCHAIN "' in script
    ), "check what was installed"
    for number, step in enumerate(steps):
        run = step.get("run", "")
        # no step asks for a moving channel, by install, by `cargo +channel`, or as the default
        assert not re.search(
            r"toolchain install\s+(stable|beta|nightly)|\+(stable|beta|nightly)\b|--default-toolchain",
            run,
        ), step
        if re.search(r"\b(cargo|rustc)\b", run) and number != install:
            assert number > install, f"{step.get('name')} runs before the toolchain is installed"
        if "rust-cache" in step.get("uses", ""):
            assert number > install

    section = _k1_section()
    assert "RUSTUP_TOOLCHAIN" in section and f"release {pin}" in section

    # The numbers: one named run, and what its caches were, before any table that says "cold".
    run_link = re.search(
        r"\[run (\d+)\]\(https://github\.com/SeayInsights/dream-studio/actions/runs/\1\)", section
    )
    assert run_link, "the measured numbers must link the run they were read from"
    table = section.index("| | Windows x86_64")
    assert run_link.start() < table
    caption = section[run_link.start() : table]
    assert "`Cache not found`" in caption and "`No cache found`" in caption, "say what 'cold' was"
    assert "cache-restored" in caption, "say which run restored a cache"
    for word in re.finditer(r"\bcold\b", section, re.I):
        assert word.start() > run_link.start(), "'cold' is used before its run is named"
    assert "(cold run)" in section[table : table + 200]


def _payload_uses(root: Path) -> list[str]:
    """Every line of the Ada sources that names the `payload` key, in code (not a comment)."""
    uses = []
    for source in sorted([*(root / "src").glob("*.ad?"), *(root / "capi").glob("*.ad?")]):
        for line in source.read_text(encoding="utf-8").splitlines():
            code = line.split("--", 1)[0]
            if "K_Payload" in code or '"payload"' in code:
                uses.append(code.strip())
    return uses


def _refuses_non_finite(abi_body: str) -> bool:
    """The ABI layer refuses a double that fails `'Valid`: the refusal is in the else branch."""
    return bool(re.search(r"if C\.Num'Valid then.*?else\s+Ok := False;", abi_body, re.S))


def test_the_corpus_coverage_is_stated_and_non_finite_floats_are_refused():
    """The document states the corpus coverage from the file, and NaN and infinity reach the ABI."""
    events = [
        json.loads(line)
        for line in (SPARK / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    total = len(events)
    placeholders = sum(1 for e in events if e["event"].get("payload") == {"k": 1})
    section = _k1_section()
    stated = re.search(r"(\d+) of the (\d+) carry the stand-in", section)
    assert stated, "the document must state how many payloads are the placeholder"
    assert (int(stated.group(1)), int(stated.group(2))) == (placeholders, total)
    other = re.search(r"and (\d+) carry some other value or none", section)
    assert other and int(other.group(1)) == total - placeholders
    assert f"{placeholders} of them carry a placeholder payload" in section

    def shape(e: dict) -> str:
        if "payload" not in e["event"]:
            return "absent"
        p = e["event"]["payload"]
        return {dict: "object", list: "array", str: "string", type(None): "null"}.get(
            type(p), "number"
        )

    counts = {
        k: sum(1 for e in events if shape(e) == k)
        for k in ("object", "absent", "null", "number", "string", "array")
    }
    assert (
        counts["object"]
        + counts["absent"]
        + counts["null"]
        + counts["number"]
        + counts["string"]
        + counts["array"]
        == total
    ), "a payload shape the document does not describe"
    for sentence in (
        f"an object in {counts['object']} events",
        f"no payload ({counts['absent']})",
        f"a number ({counts['number']})",
        "It has no boolean or non-empty array payload",
    ):
        assert sentence in section, sentence
    assert not any(isinstance(e["event"].get("payload"), bool) for e in events)
    assert not any(e["event"].get("payload") for e in events if shape(e) == "array")

    # The claim that a placeholder loses nothing: the core asks one thing about `payload`.
    uses = _payload_uses(SPARK)
    allowed = (
        r'K_Payload : constant String := "payload";',
        r'Same \(T, "payload"\)',
        r"Has \(V, K_Payload\)",
        r"Kind_Is \(E\.Top, K_Payload, Object_Value\)",
    )
    for use in uses:
        rest = use
        for rule in allowed:
            rest = re.sub(rule, "", rest)
        assert "K_Payload" not in rest and '"payload"' not in rest, f"payload is read here: {use}"
    assert any("Kind_Is (E.Top, K_Payload, Object_Value)" in use for use in uses)

    # NaN and infinity reach the ABI through the raw C record, in the Rust unit tests that the
    # linked build runs, and the refusal they exercise is in the ABI layer.
    abi_body = (SPARK / "capi" / "dsk_abi.adb").read_text(encoding="utf-8")
    assert _refuses_non_finite(abi_body)
    assert not _refuses_non_finite(abi_body.replace("if C.Num'Valid then", "if True then"))
    lib = (CRATE / "src" / "lib.rs").read_text(encoding="utf-8")
    tests = lib[lib.index("mod non_finite_doubles") :]
    for needle in ("f64::NAN", "f64::INFINITY", "f64::NEG_INFINITY", "dsk_validate(", "rc, 1"):
        assert needle in tests, needle
    assert "clamp" not in tests.split("fn call(", 1)[1], "the raw bits go in unclamped"
    assert "fn nan_and_both_infinities_are_refused_through_the_abi" in tests
    assert "spark::non_finite_doubles" in section


LOCK_USE = re.compile(
    r"\bMutex\b|\bRwLock\b|\bCondvar\b|\bSemaphore\b|\bparking_lot\b|\.lock\s*\(|\bspin::"
)


def _lock_uses(rust_source: str) -> list[str]:
    """Every lock primitive in the code of a Rust file (comments left out)."""
    code = "\n".join(line.split("//", 1)[0] for line in rust_source.splitlines())
    return LOCK_USE.findall(code)


def _function(source: str, name: str) -> str:
    start = source.index(f"fn {name}(")
    return source[start : source.index("\n}\n", start) + 3]


def test_the_threads_test_rejects_a_mutex_held_across_the_call():
    """The threads test must fail when the calls are serialised, not merely fail to crash.

    The Rust test (`unserialised_threads_hazard`) demands two calls inside the core at once and,
    on three or more cores, scaling; its mutation runs are in the pull request that wrote it.
    This test is the part that does not need Ada: it rejects any lock primitive in the file, and
    shows that the rejection fires on the mutations that matter.
    """
    abi = (CRATE / "tests" / "abi.rs").read_text(encoding="utf-8")
    assert "#[ignore]" not in abi
    assert _lock_uses(abi) == [], "a lock in the test file can serialise the threads"

    runner = _function(abi, "run_threads")
    threads_test = _function(abi, "unserialised_threads_hazard")
    # the evidence the test demands: overlap, and scaling where the machine can show it
    assert "run_threads(THREADS, true)" in threads_test
    assert re.search(r"assert!\(\s*most > 1", threads_test)
    assert "available_parallelism" in threads_test and "if cores >= 3 {" in threads_test
    assert re.search(r"many\s*<\s*one\s*\*", threads_test)
    assert "fetch_add" in runner and "fetch_max" in runner
    assert "Barrier" in runner, "the threads are released together"

    call = "let v = spark::validate(&e, &tax).unwrap();"
    assert call in runner
    for mutated in (
        # a mutex around the call, inside the counted region
        runner.replace(
            call,
            "static L: std::sync::Mutex<()> = std::sync::Mutex::new(());\n"
            "let g = L.lock().unwrap();\n" + call + "\ndrop(g);",
        ),
        # a mutex around the loop body
        runner.replace("for _ in 0..CALLS {", "for _ in 0..CALLS {\nlet _g = L.lock().unwrap();"),
        # a read-write lock, taken for writing
        runner.replace(call, "let _g = RW.write().unwrap();\n" + call).replace(
            "start.wait();",
            "static RW: std::sync::RwLock<()> = std::sync::RwLock::new(());\nstart.wait();",
        ),
    ):
        assert mutated != runner
        assert _lock_uses(mutated), mutated
    # the wrapper takes none either (test_the_rust_wrapper_takes_no_lock names the strings)
    assert _lock_uses((CRATE / "src" / "lib.rs").read_text(encoding="utf-8")) == []
