"""The SPARK core is built, replayed and proved in CI on Linux and on ARM64 macOS, with nothing soft.

The optional component is adopted only while ``.github/workflows/kernel-spark.yml`` passes on an
x86_64 Linux runner and on an Apple-silicon runner. These tests read the workflow, the toolchain
lock and the project files and fail when a step that makes that evidence is dropped, made
non-blocking, or pointed at something that is not the pinned toolchain. They do not run Ada: the
workflow does.
"""

from __future__ import annotations

import copy
import json
import re
import shlex
from datetime import datetime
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


EVIDENCE = REPO / "docs" / "architecture" / "kernel-spark-ci-run-52632688131.json"
ADVISORY_STEP_CONDITION = "runner.os == 'macOS'"


def _k1_raw() -> str:
    """The K1 decision section of the architecture document, as written."""
    text = DOC.read_text(encoding="utf-8")
    start = text.index("## The K1 decision")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def _k1_section() -> str:
    """The same, whitespace collapsed so that a wrapped sentence reads as one line."""
    return " ".join(_k1_raw().split())


def _trigger_narrowing(triggers: dict) -> list[str]:
    """Everything that makes a trigger fire for less than every pull request or push to main.

    A trigger passes only as `{branches: [main]}` exactly; any other key (`paths`,
    `paths-ignore`, `types`, `branches-ignore`, `tags`, ...) or other value is reported, whatever
    its name, so a filter spelled in a way nobody listed is still refused.
    """
    found = []
    for event in ("pull_request", "push"):
        config = triggers.get(event)
        if config != {"branches": ["main"]}:
            found.append(f"{event}: {config!r}")
    found += [
        f"event {e}" for e in triggers if e not in ("pull_request", "push", "workflow_dispatch")
    ]
    return found


def test_spark_jobs_trigger_on_every_path_that_can_break_them(workflow: dict, job: dict):
    """No filter of any kind: what the jobs build is the repository on a runner.

    The first version ran only for kernel/spark, rust/ds-kernel-spark and the workflow file, so a
    change anywhere else that broke the build was not seen, and a path-filtered workflow cannot
    be a required check either (a skipped one stays pending and blocks the merge).
    """
    assert _trigger_narrowing(_triggers(workflow)) == []
    # the checker sees each way of narrowing, including ones nobody named
    plain = {"pull_request": {"branches": ["main"]}, "push": {"branches": ["main"]}}
    assert _trigger_narrowing(plain) == []
    for event, extra in (
        ("pull_request", {"paths": ["kernel/spark/**"]}),
        ("pull_request", {"paths-ignore": ["docs/**"]}),
        ("pull_request", {"types": ["labeled"]}),
        ("pull_request", {"branches-ignore": ["wip/**"]}),
        ("push", {"tags": ["v*"]}),
        ("push", {"paths": ["rust/**"]}),
    ):
        narrowed = {**plain, event: {**plain[event], **extra}}
        assert _trigger_narrowing(narrowed), (event, extra)
    assert _trigger_narrowing({**plain, "schedule": [{"cron": "0 0 * * *"}]})
    assert _trigger_narrowing({"push": {"branches": ["main"]}})

    # no job or step can switch a run off on the event, the branch or the changed files
    assert "if" not in job, "a job-level condition is a filter by another name"
    for step in job["steps"]:
        assert step.get("if", ADVISORY_STEP_CONDITION) == ADVISORY_STEP_CONDITION, step
    assert "continue-on-error" not in job

    # The document says which of the two the jobs are, from a dated list it names.
    section = _k1_section()
    answer = re.findall(r"\*\*Required check: (yes|no)\b", section)
    assert (
        len(answer) == 1
    ), "the architecture document must say once whether the spark jobs are required"
    listed = re.search(
        r"required status checks of branch protection on `main`, as read from the GitHub API on "
        r"(\d{4}-\d{2}-\d{2}), were exactly (.+?); (?:neither|both)",
        section,
    )
    assert listed, "the document must name, with a date, the required checks it read"
    required = re.findall(r"`([^`]+)`", listed.group(2))
    assert required and len(set(required)) == len(required)
    spark_jobs = {f"spark ({os_})" for os_ in job["strategy"]["matrix"]["os"]}
    assert job["name"] == "spark (${{ matrix.os }})"
    on_the_list = spark_jobs & set(required)
    assert (answer[0] == "yes") == (on_the_list == spark_jobs), "the answer disagrees with the list"
    assert on_the_list in (set(), spark_jobs), "one of the two jobs is required and not the other"
    assert ("advisory" in section) == (answer[0] == "no")
    assert section.count("no path filter") == 1, "the no-filter claim is made once, in one place"

    # Windows is not in the matrix, and the document calls its build unsupported rather than
    # leaving a reader to infer it from a missing job.
    assert not any("windows" in os_ for os_ in job["strategy"]["matrix"]["os"])
    assert section.count("The Windows build is unsupported") == 1
    assert "LNK4078" in section and "LNK4254" in section


RUST_VARIABLE = re.compile(r"\b(RUSTUP\w*|RUSTC\w*|RUSTFLAGS|RUSTDOC\w*|RUST_\w+|CARGO_\w+)\b")
INSTALL = (
    'rustup toolchain install "$RUSTUP_TOOLCHAIN" --profile minimal --component rustfmt,clippy'
)
VERSION = 'rustc --version | grep -F "rustc $RUSTUP_TOOLCHAIN "'
SDK_ENV = 'echo "SDKROOT=$(xcrun --show-sdk-path)" >> "$GITHUB_ENV"'


def _toolchain_overrides(workflow: dict, job: dict, shell_scripts: list[str]) -> list[str]:
    """Every way, in the workflow or in a script it runs, to run cargo on another Rust release.

    The one allowed setter is the workflow-level `RUSTUP_TOOLCHAIN` and the one allowed install
    reads it. Anything else that names a rust or cargo variable, writes the job environment or
    path (but the one macOS SDK line), picks a channel with `+name`, runs rustup at all, or uses
    an action that is not on the short list is reported, at workflow, job and step level.
    """
    found = []
    scopes = [("job", job.get("env", {}))]
    scopes += [(f"step {s.get('name')}", s.get("env", {})) for s in job["steps"]]
    for scope, env in scopes:
        found += [f"{scope} env {k}" for k in env if RUST_VARIABLE.search(k)]
    found += [
        f"workflow env {k}"
        for k in workflow.get("env", {})
        if RUST_VARIABLE.search(k) and k != "RUSTUP_TOOLCHAIN"
    ]
    for step in job["steps"]:
        uses = step.get("uses", "")
        allowed = r"(actions/(checkout|setup-python|cache)|Swatinem/rust-cache)@[0-9a-f]{40}"
        if uses and not re.match(allowed, uses):
            found.append(f"uses {uses}")
        run = step.get("run", "")
        if ("GITHUB_ENV" in run or "GITHUB_PATH" in run) and run.strip() != SDK_ENV:
            found.append(f"environment file written by {step.get('name')}")
        for line in run.splitlines():
            code = line.split("#", 1)[0].strip()
            if re.search(r"\brustup\b", code) and code != INSTALL:
                found.append(f"rustup: {code}")
            if RUST_VARIABLE.search(code) and code not in (INSTALL, VERSION):
                found.append(f"rust variable: {code}")
            if re.search(r"\b(cargo|rustc|rustdoc|rustfmt|clippy-driver)\s+\+", code):
                found.append(f"channel selected: {code}")
    for script in shell_scripts:
        found += [
            f"script names {w}"
            for w in re.findall(r"RUSTUP\w*|\brustup\b|GITHUB_ENV|GITHUB_PATH|\bcargo\s+\+", script)
        ]
    return found


def _figures() -> dict:
    return json.loads(EVIDENCE.read_text(encoding="utf-8"))


def _seconds(start: str, end: str) -> int:
    def parse(stamp: str) -> datetime:
        return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")

    return round((parse(end) - parse(start)).total_seconds())


def _per_call(replay_ms: dict) -> tuple[float, float]:
    """Microseconds per event and nanoseconds per grammar check, from the replay timer."""
    return replay_ms["events"] / 122 * 1000, replay_ms["iso"] / replay_ms["iso_calls"] * 1e6


def _minutes(seconds: int) -> str:
    return f"{seconds // 60} min {seconds % 60} s"


def _step_seconds(job: dict, prefix: str) -> int:
    (step,) = [s for s in job["steps"] if s["name"].startswith(prefix)]
    return _seconds(step["started_at"], step["completed_at"])


def _table_row(raw: str, label: str) -> list[str]:
    (line,) = [ln for ln in raw.splitlines() if ln.startswith(f"| {label}")]
    return [cell.strip() for cell in line.strip().strip("|").split("|")][1:]


def _lock_megabytes() -> dict[str, tuple[int, int]]:
    """(gnat + gprbuild, with gnatprove) in decimal megabytes per platform, from the lock."""
    size: dict[tuple[str, str], int] = {}
    for line in (SPARK / "toolchain.lock").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            name, platform, _sha, nbytes, _url = line.split()
            size[(name, platform)] = int(nbytes)
    out = {}
    for platform in ("windows-x86_64", "linux-x86_64", "macos-arm64"):
        base = size[("gnat", platform)] + size[("gprbuild", platform)]
        out[platform] = (round(base / 1e6), round((base + size[("gnatprove", platform)]) / 1e6))
    return out


def test_the_linked_crate_toolchain_is_pinned_and_timings_name_their_run(workflow: dict, job: dict):
    """The Rust compiler is a release nothing can override; every figure is from a named run."""
    pin = workflow["env"]["RUSTUP_TOOLCHAIN"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", pin), f"{pin!r} is not a release"
    scripts = [p.read_text(encoding="utf-8") for p in sorted(SPARK.glob("*.sh"))]
    assert _toolchain_overrides(workflow, job, scripts) == []
    assert not list(CRATE.glob("rust-toolchain*")), "a toolchain file would be a second pin"
    assert "rustup" not in (CRATE / "build.rs").read_text(encoding="utf-8").lower()

    steps = job["steps"]
    install = next(i for i, s in enumerate(steps) if "rustup toolchain install" in s.get("run", ""))
    assert 'rustc --version | grep -F "rustc $RUSTUP_TOOLCHAIN "' in steps[install]["run"]
    for number, step in enumerate(steps):
        if re.search(r"\b(cargo|rustc)\b", step.get("run", "")) and number != install:
            assert number > install, f"{step.get('name')} runs before the toolchain is installed"
        if "rust-cache" in step.get("uses", ""):
            assert number > install

    # the checker finds each way round the pin, in a workflow that is otherwise this one
    def broken(edit):
        wf, jb = copy.deepcopy(workflow), copy.deepcopy(job)
        edit(wf, jb)
        return _toolchain_overrides(wf, jb, scripts)

    def add_step(run):
        return lambda wf, jb: jb["steps"].insert(install + 1, {"name": "x", "run": run})

    for run in (
        'echo "RUSTUP_TOOLCHAIN=stable" >> "$GITHUB_ENV"',
        'echo "RUSTUP_TOOLCHAIN=stable" >> ${GITHUB_ENV}',
        'echo "RUSTUP_TOOLCHAIN=stable" | Out-File -Append $env:GITHUB_ENV',
        'echo "/x/bin" >> "$GITHUB_PATH"',
        "rustup default stable",
        "rustup override set nightly",
        "rustup toolchain install stable",
        "cargo +stable test",
        "cargo +nightly clippy",
        "RUSTUP_TOOLCHAIN=stable cargo test",
        "export RUSTUP_TOOLCHAIN=stable",
        "RUSTC=/usr/bin/rustc cargo test",
    ):
        assert broken(add_step(run)), run
    assert broken(lambda wf, jb: jb.setdefault("env", {}).update(RUSTUP_TOOLCHAIN="stable"))
    assert broken(
        lambda wf, jb: jb["steps"][install].setdefault("env", {}).update(RUSTUP_TOOLCHAIN="stable")
    )
    assert broken(lambda wf, jb: wf["env"].update(RUSTUP_HOME="/x"))
    assert broken(
        lambda wf, jb: jb["steps"].insert(install + 1, {"uses": "dtolnay/rust-toolchain@stable"})
    )

    # the document states the pin, and every figure in it is the stored run's
    raw = _k1_raw()
    section = _k1_section()
    assert section.count("RUSTUP_TOOLCHAIN") >= 1 and f"release {pin}" in section
    data = _figures()
    run, cached = data["run"], data["cache_restored_run"]

    # the stored file is named by the run it holds, and the document names that file
    assert EVIDENCE.name == f"kernel-spark-ci-run-{run['id']}.json"
    assert section.count(f"docs/architecture/{EVIDENCE.name}") == 1

    # the dated list of required checks is the one that was stored with the run
    read = data["branch_protection_read"]
    listed = re.search(
        r"required status checks of branch protection on `main`, as read from the GitHub API on "
        r"(\d{4}-\d{2}-\d{2}), were exactly (.+?); (?:neither|both)",
        section,
    )
    assert listed and listed.group(1) == read["on"]
    assert re.findall(r"`([^`]+)`", listed.group(2)) == read["required_status_checks"]

    # what is not pinned, said so
    assert section.count("hand-measured") >= 1
    assert "are hand-measured and are not pinned by the stored file" in section

    # one run id, in the link text, the link target, the stored file, and the commit
    link = re.findall(
        r"\[run (\d+)\]\((https://github\.com/SeayInsights/dream-studio/actions/runs/(\d+))\)",
        section,
    )
    assert [(text, target) for text, _url, target in link] == [
        (str(run["id"]), str(run["id"])),
        (str(cached["id"]), str(cached["id"])),
    ]
    assert [url for _t, url, _i in link] == [run["url"], cached["url"]]
    assert (
        f"commit `{run['head_sha'][:8]}`" in section
        and f"commit `{cached['head_sha'][:8]}`" in section
    )
    assert f"({data['replaced_run_id']})" in section
    assert run["event"] == "push" and run["cold"] and not cached["cold"]
    assert "the push to `main` that merged #1116" in section

    # what "cold" was, from the stored log facts, and what the other run restored
    for name, facts in run["log_facts"].items():
        assert facts["toolchain_download_cache"] == "Cache not found for input keys"
        assert facts["rust_cache"] == "No cache found."
    for name, facts in cached["log_facts"].items():
        assert (
            facts["toolchain_download_cache"]
            == facts["rust_cache"]
            == "Cache restored successfully"
        )
    assert "`Cache not found`" in section and "`No cache found`" in section
    assert "cache-restored" in section
    first_cold = re.search(r"\bcold\b", section, re.I)
    assert first_cold and first_cold.start() > section.index("[run ")

    # the table, cell by cell, from the stored step timings
    ubuntu, macos = run["jobs"]["spark (ubuntu-24.04)"], run["jobs"]["spark (macos-15)"]
    assert _table_row(raw, "Toolchain fetch")[1:] == [
        f"{_step_seconds(j, 'Fetch the pinned toolchain')} s" for j in (ubuntu, macos)
    ]
    assert _table_row(raw, "`build.sh all`")[1:] == [
        f"{_step_seconds(j, 'Build, replay, prove')} s" for j in (ubuntu, macos)
    ]
    assert _table_row(raw, "Rust crate, cold")[1] == (
        f"`cargo test --features ada` step (Ada build, link, tests): "
        f"{_step_seconds(ubuntu, 'cargo test --features ada')} s"
    )
    assert _table_row(raw, "Rust crate, cold")[2] == (
        f"the same step: {_step_seconds(macos, 'cargo test --features ada')} s"
    )
    assert _table_row(raw, "Whole CI job")[1:] == [
        _minutes(_seconds(j["started_at"], j["completed_at"])) for j in (ubuntu, macos)
    ]
    sizes = []
    for name in ("spark (ubuntu-24.04)", "spark (macos-15)"):
        f = run["log_facts"][name]
        a, b = f["stripped_replay_bytes_without_ada"], f["stripped_replay_bytes_with_ada"]
        sizes.append(f"{a:,} B / {b:,} B (+{b - a:,})")
    assert _table_row(raw, "Stripped `replay` binary")[1:] == sizes
    megabytes = _lock_megabytes()
    assert _table_row(raw, "Toolchain download")[0:] == [
        f"{megabytes[p][0]} MB ({megabytes[p][1]} MB)"
        for p in ("windows-x86_64", "linux-x86_64", "macos-arm64")
    ]
    # the header names the runs the columns came from
    assert (
        "| | Windows x86_64 (by hand) | Linux x86_64 (cold run) | macOS ARM64 (cold run) |" in raw
    )

    # the prose figures
    linux, mac = (
        run["log_facts"][n]["replay_ms"] for n in ("spark (ubuntu-24.04)", "spark (macos-15)")
    )
    (le, lg), (me, mg) = _per_call(linux), _per_call(mac)
    assert (
        f"{le:.1f} microseconds per event and {lg:.0f} nanoseconds per grammar check on Linux, "
        f"{me:.1f} microseconds and {mg:.0f} nanoseconds on macOS, and {linux['total']:.1f} ms and "
        f"{mac['total']:.1f} ms for the replay of 45,095 calls"
    ) in section
    cached_jobs = cached["jobs"]
    assert (
        f"the whole job took {_minutes(_seconds(cached_jobs['spark (ubuntu-24.04)']['started_at'], cached_jobs['spark (ubuntu-24.04)']['completed_at']))} on Linux "
        f"and {_minutes(_seconds(cached_jobs['spark (macos-15)']['started_at'], cached_jobs['spark (macos-15)']['completed_at']))} on macOS"
    ) in section
    for name in run["log_facts"]:
        f = run["log_facts"][name]
        assert (f["checks_proved"], f["flow_checks"], f["prover_checks"]) == (430, 78, 352)
    assert "430 of 430 checks (78 by flow analysis, 352 by provers)" in section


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


# ---- the whole workflow, as reviewed ---------------------------------------------------------
#
# Not a list of things the workflow must not do (a filter, an override, a `|| true`, a quote
# inside a variable name, a test filter that matches nothing): the next way to weaken it is not on
# any list. So the YAML is parsed, every run script is cut into commands and each command into
# the words a shell would see (quotes removed, comments dropped), and the whole of it is compared
# with this copy. A change to the workflow, however small, is a change to this copy, and so is
# read as one.
def _words(script: str) -> list[list[str]]:
    lines = (shlex.split(line, comments=True, posix=True) for line in script.splitlines())
    return [words for words in lines if words]


def _normal_form(node):
    if isinstance(node, dict):
        return {
            ("on" if key is True else key): _words(value) if key == "run" else _normal_form(value)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_normal_form(item) for item in node]
    return node


GOLDEN_WORKFLOW = {
    "name": "SPARK kernel core",
    "on": {
        "pull_request": {"branches": ["main"]},
        "push": {"branches": ["main"]},
        "workflow_dispatch": None,
    },
    "permissions": {"contents": "read"},
    "concurrency": {
        "group": "kernel-spark-${{ github.event_name == 'pull_request' && github.ref "
        "|| github.sha }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    },
    "env": {"FORCE_JAVASCRIPT_ACTIONS_TO_NODE24": True, "RUSTUP_TOOLCHAIN": "1.101.0"},
    "jobs": {
        "spark": {
            "name": "spark (${{ matrix.os }})",
            "runs-on": "${{ matrix.os }}",
            "timeout-minutes": 90,
            "env": {"DS_SPARK_REQUIRE_WITNESS": "1"},
            "strategy": {"fail-fast": False, "matrix": {"os": ["ubuntu-24.04", "macos-15"]}},
            "steps": [
                {"uses": "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"},
                {
                    "uses": "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065",
                    "with": {"python-version": "3.12"},
                },
                {
                    "name": "Reject prover escapes (and prove the checker catches " "each one)",
                    "shell": "bash",
                    "run": [["python", "-I", "kernel/spark/check_no_escapes.py", "--self-test"]],
                },
                {
                    "name": "Cache the toolchain downloads",
                    "uses": "actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
                    "with": {
                        "path": "${{ runner.temp }}/spark-toolchain/download",
                        "key": "spark-toolchain-${{ runner.os }}-${{ "
                        "runner.arch }}-${{ "
                        "hashFiles('kernel/spark/toolchain.lock') }}",
                    },
                },
                {
                    "name": "Fetch the pinned toolchain (SHA-256 and size verified "
                    "before unpacking)",
                    "shell": "bash",
                    "run": [["kernel/spark/fetch_toolchain.sh", "$RUNNER_TEMP/spark-toolchain"]],
                },
                {
                    "name": "Point GNAT at the macOS SDK",
                    "if": "runner.os == 'macOS'",
                    "shell": "bash",
                    "run": [["echo", "SDKROOT=$(xcrun --show-sdk-path)", ">>", "$GITHUB_ENV"]],
                },
                {
                    "name": "Platform and tool versions",
                    "shell": "bash",
                    "env": {"SPARK_TOOLCHAIN": "${{ runner.temp " "}}/spark-toolchain/install"},
                    "run": [
                        ["uname", "-srm"],
                        [
                            "for",
                            "b",
                            "in",
                            "$SPARK_TOOLCHAIN/*/*/bin;",
                            "do",
                            "PATH=$b:$PATH;",
                            "done",
                        ],
                        ["gcc", "--version"],
                        ["gprbuild", "--version"],
                        ["gnatprove", "--version"],
                    ],
                },
                {
                    "name": "Build, replay, prove (build.sh all)",
                    "shell": "bash",
                    "env": {"SPARK_TOOLCHAIN": "${{ runner.temp " "}}/spark-toolchain/install"},
                    "run": [["kernel/spark/build.sh", "all"]],
                },
                {
                    "name": "Rust toolchain (pinned by RUSTUP_TOOLCHAIN)",
                    "shell": "bash",
                    "run": [
                        [
                            "rustup",
                            "toolchain",
                            "install",
                            "$RUSTUP_TOOLCHAIN",
                            "--profile",
                            "minimal",
                            "--component",
                            "rustfmt,clippy",
                        ],
                        ["rustc", "--version", "|", "grep", "-F", "rustc $RUSTUP_TOOLCHAIN "],
                    ],
                },
                {
                    "uses": "Swatinem/rust-cache@d1527c8f67ef9af357290475d4af4b0fab8f12e0",
                    "with": {"workspaces": "rust/ds-kernel-spark"},
                },
                {
                    "name": "Format and lint",
                    "shell": "bash",
                    "working-directory": "rust/ds-kernel-spark",
                    "run": [
                        [
                            "cargo",
                            "fmt",
                            "--check",
                            "&&",
                            "cargo",
                            "clippy",
                            "--release",
                            "--locked",
                            "--all-targets",
                            "--",
                            "-D",
                            "warnings",
                        ]
                    ],
                },
                {
                    "name": "Default build (no Ada) and its tests",
                    "shell": "bash",
                    "working-directory": "rust/ds-kernel-spark",
                    "run": [["cargo", "test", "--release", "--locked"]],
                },
                {
                    "name": "cargo test --features ada (the linked core)",
                    "shell": "bash",
                    "working-directory": "rust/ds-kernel-spark",
                    "env": {"DS_SPARK_TOOLCHAIN": "${{ runner.temp " "}}/spark-toolchain/install"},
                    "run": [
                        [
                            "cargo",
                            "clippy",
                            "--release",
                            "--locked",
                            "--all-targets",
                            "--features",
                            "ada",
                            "--",
                            "-D",
                            "warnings",
                        ],
                        ["cargo", "test", "--release", "--locked", "--features", "ada"],
                    ],
                },
                {
                    "name": "Replay every vector through the linked core",
                    "shell": "bash",
                    "working-directory": "rust/ds-kernel-spark",
                    "env": {"DS_SPARK_TOOLCHAIN": "${{ runner.temp " "}}/spark-toolchain/install"},
                    "run": [
                        [
                            "cargo",
                            "run",
                            "--release",
                            "--locked",
                            "--features",
                            "ada",
                            "--bin",
                            "replay",
                            "--",
                            "../../kernel/spark/vectors.tsv",
                            "|",
                            "tee",
                            "replay.log",
                        ],
                        ["grep", "-q", "ALL VECTORS PASSED", "replay.log"],
                    ],
                },
                {
                    "name": "Threads without a lock, repeated",
                    "shell": "bash",
                    "working-directory": "rust/ds-kernel-spark",
                    "env": {"DS_SPARK_TOOLCHAIN": "${{ runner.temp " "}}/spark-toolchain/install"},
                    "run": [
                        ["for", "i", "in", "1", "2", "3", "4", "5;", "do"],
                        [
                            "cargo",
                            "test",
                            "--release",
                            "--locked",
                            "--features",
                            "ada",
                            "--test",
                            "abi",
                            "--",
                            "--exact",
                            "--nocapture",
                            "unserialised_threads_hazard",
                            "|",
                            "tee",
                            "abi-threads.log",
                        ],
                        ["grep", "-qx", "running 1 test", "abi-threads.log"],
                        ["grep", "-q", "cores available to the scaling check", "abi-threads.log"],
                        [
                            "cargo",
                            "test",
                            "--release",
                            "--locked",
                            "--features",
                            "ada",
                            "--lib",
                            "--",
                            "--exact",
                            "--nocapture",
                            "spark::probe::calls_run_inside_the_core_at_the_same_moment",
                            "|",
                            "tee",
                            "witness.log",
                        ],
                        ["grep", "-qx", "running 1 test", "witness.log"],
                        ["done"],
                    ],
                },
                {
                    "name": "Binary sizes (stripped release)",
                    "shell": "bash",
                    "working-directory": "rust/ds-kernel-spark",
                    "env": {"DS_SPARK_TOOLCHAIN": "${{ runner.temp " "}}/spark-toolchain/install"},
                    "run": [
                        ["cargo", "build", "--release", "--locked", "--bin", "replay"],
                        ["cp", "target/release/replay", "replay-without-ada"],
                        [
                            "cargo",
                            "build",
                            "--release",
                            "--locked",
                            "--features",
                            "ada",
                            "--bin",
                            "replay",
                        ],
                        ["wc", "-c", "replay-without-ada", "target/release/replay"],
                    ],
                },
                {
                    "name": "The build left the tree unchanged",
                    "shell": "bash",
                    "run": [
                        [
                            "git",
                            "status",
                            "--porcelain",
                            "--untracked-files=no",
                            "|",
                            "tee",
                            "status.txt;",
                            "test",
                            "!",
                            "-s",
                            "status.txt",
                        ]
                    ],
                },
            ],
        }
    },
}


def test_the_workflow_is_exactly_the_reviewed_one(workflow: dict):
    assert _normal_form(workflow) == GOLDEN_WORKFLOW


def test_the_golden_comparison_sees_each_way_of_weakening_the_workflow(workflow: dict):
    """The comparison above, shown to fail on the changes that matter, in a copy of the real one."""
    steps = lambda wf: wf["jobs"]["spark"]["steps"]  # noqa: E731
    cargo = lambda wf: next(  # noqa: E731
        s for s in steps(wf) if "cargo test --release --locked --features ada" in s.get("run", "")
    )
    threads = lambda wf: next(  # noqa: E731
        s for s in steps(wf) if s.get("name") == "Threads without a lock, repeated"
    )
    edits = {
        "if on a step": lambda wf: steps(wf)[2].update({"if": "runner.os == 'macOS'"}),
        "matrix exclude": lambda wf: wf["jobs"]["spark"]["strategy"]["matrix"].update(
            {"exclude": [{"os": "macos-15"}]}
        ),
        "runs-on literal": lambda wf: wf["jobs"]["spark"].update({"runs-on": "ubuntu-latest"}),
        "|| true": lambda wf: cargo(wf).update({"run": cargo(wf)["run"].rstrip() + " || true\n"}),
        "set +e": lambda wf: cargo(wf).update({"run": "set +e\n" + cargo(wf)["run"]}),
        "dropped --locked": lambda wf: cargo(wf).update(
            {"run": cargo(wf)["run"].replace(" --locked", "", 1)}
        ),
        "filter matches nothing": lambda wf: threads(wf).update(
            {
                "run": threads(wf)["run"].replace(
                    "unserialised_threads_hazard |", "unserialised_threads_hazardX |", 1
                )
            }
        ),
        "loop runs zero times": lambda wf: threads(wf).update(
            {"run": threads(wf)["run"].replace("for i in 1 2 3 4 5", "for i in", 1)}
        ),
        "quoted variable name": lambda wf: steps(wf)[2].update(
            {"run": 'export "RUST""UP_TOOLCHAIN=stable"\n' + steps(wf)[2]["run"]}
        ),
        "witness not required": lambda wf: wf["jobs"]["spark"]["env"].pop(
            "DS_SPARK_REQUIRE_WITNESS"
        ),
        "continue-on-error": lambda wf: steps(wf)[2].update({"continue-on-error": True}),
    }
    for name, edit in edits.items():
        changed = copy.deepcopy(workflow)
        edit(changed)
        assert _normal_form(changed) != GOLDEN_WORKFLOW, name
    # and a harmless re-quoting or a comment is not a change: the words are what is compared
    same = copy.deepcopy(workflow)
    step = next(s for s in steps(same) if s.get("name", "").startswith("Fetch the pinned"))
    step["run"] = '# a comment\nkernel/spark/fetch_toolchain.sh "$RUNNER_TEMP/spark-toolchain"\n'
    assert _normal_form(same) == GOLDEN_WORKFLOW


# ---- no synchronisation anywhere a call to the core can wait ------------------------------
#
# A list of lock names (Mutex, RwLock, ...) misses the next spelling: an atomic flag spun on, a
# channel used as a token, a Once, a crate nobody listed. So the rule is the other way round:
# each Rust file on the path of a call names exactly the imports, std paths and statics it needs,
# and anything else is reported. A lock needs a type from somewhere, a static to live in, or a
# crate, and every one of those is a name this list has to contain.
def _rust_code(source: str) -> str:
    """The code of a Rust file with comments and the inside of string and char literals blanked."""
    out, i, n = [], 0, len(source)
    while i < n:
        two = source[i : i + 2]
        if two == "//":
            while i < n and source[i] != "\n":
                i += 1
        elif two == "/*":
            depth = 1
            i += 2
            while i < n and depth:
                depth += source.startswith("/*", i) - source.startswith("*/", i)
                i += 2 if source.startswith(("/*", "*/"), i) else 1
        elif source[i] == '"':
            i += 1
            while i < n and source[i] != '"':
                i += 2 if source[i] == "\\" else 1
            i += 1
            out.append('""')
        elif source[i] == "'" and re.match(r"'(\\.|[^\\'])'", source[i:]):
            i += len(re.match(r"'(\\.|[^\\'])'", source[i:]).group(0))
            out.append("' '")
        else:
            out.append(source[i])
            i += 1
    return "".join(out)


_USE = re.compile(r"\buse\s+([^;]+);")
_PATH = re.compile(r"\b([A-Za-z_]\w*)((?:\s*::\s*[A-Za-z_]\w*)+)")
_STATIC = re.compile(r"\bstatic\s+(?:mut\s+)?([A-Za-z_]\w*)")
_ROOTS = {"self", "crate", "super", "std", "core", "alloc"}


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _sync_violations(
    source: str,
    *,
    uses: set[str],
    std_paths: set[str],
    statics: set[str],
    roots: set[str],
    thread_local: bool = False,
) -> list[str]:
    """What a Rust file names that its allow-lists do not."""
    code = _rust_code(source)
    found = [
        f"use {_squash(m.group(1))}" for m in _USE.finditer(code) if _squash(m.group(1)) not in uses
    ]
    rest = _USE.sub("", code)
    for m in _PATH.finditer(rest):
        path, root = _squash(m.group(0)), m.group(1)
        if root in ("std", "core", "alloc"):
            if not any(path == p or path.startswith(p + "::") for p in std_paths):
                found.append(path)
        elif root[0].islower() and root not in roots | _ROOTS:
            found.append(path)  # a crate or module nobody allowed
    found += [f"static {m.group(1)}" for m in _STATIC.finditer(code) if m.group(1) not in statics]
    if re.search(r"\bthread_local\s*!", code) and not thread_local:
        found.append("thread_local")
    return found


# What each file on the path of a call to the core may name. abi.rs has no atomic, no lock, no
# static, and nothing but a barrier to wait on; lib.rs one OnceLock (the runtime initialised once);
# probe.rs (test only) the atomics that read the core's own field.
ABI_RULES = dict(
    uses={
        "ds_kernel_spark::model::{Entry,EventIn,Value,Verdict}",
        "ds_kernel_spark::spark::{self,Error,Taxonomy}",
        "ds_kernel_spark::vectors",
        "std::path::PathBuf",
        "std::sync::{Arc,Barrier}",
        "std::time::{Duration,Instant}",
    },
    std_paths={
        "std::fs::read_to_string",
        "std::thread::spawn",
        "std::thread::available_parallelism",
        "std::thread::Builder",
        "std::env::var",
    },
    statics=set(),
    roots={"ds_kernel_spark", "spark", "vectors", "f64"},
)
LIB_RULES = dict(
    uses={
        "crate::model::{Entry,EventIn,Value}",
        "serde_json::Value as Json".replace(" ", ""),
        "crate::model::{Destinations,Entry,EventIn,Value,Verdict}",
        "std::sync::OnceLock",
        "std::ffi::c_void",
        "super::*",
    },
    std_paths={
        "std::str::from_utf8",
        "std::collections::HashMap",
        "std::alloc::Layout",
        "std::alloc::alloc_zeroed",
        "std::mem::size_of",
    },
    statics={"READY"},
    roots={"serde_json", "probe", "f64", "u8", "i32"},
)
PROBE_RULES = dict(
    uses={
        "super::{validate,Taxonomy}",
        "crate::model::{Entry,EventIn,Value,Verdict}",
        "std::ptr",
        "std::sync::atomic::{AtomicBool,AtomicI32,AtomicPtr,AtomicUsize,Ordering}",
        "std::sync::Arc",
        "std::time::{Duration,Instant}",
    },
    std_paths={"std::thread::spawn", "std::env::var"},
    statics={"NEXT_SLOT", "IN_FLIGHT", "GENERATION", "SLOT"},
    roots={"ptr", "f64"},
    thread_local=True,
)


def _rules_for(name: str) -> dict:
    return {"abi.rs": ABI_RULES, "lib.rs": LIB_RULES, "probe.rs": PROBE_RULES}[name]


def _crate_source(name: str) -> str:
    where = {"abi.rs": "tests", "lib.rs": "src", "probe.rs": "src/spark"}[name]
    return (CRATE / where / name).read_text(encoding="utf-8")


def _function(source: str, name: str) -> str:
    start = source.index(f"fn {name}(")
    return source[start : source.index("\n}\n", start) + 3]


def test_the_rust_wrapper_takes_no_lock():
    """Calling the core from threads is safe because the core is, so nothing here may wait.

    Not a search for the words Mutex and LOCK: lib.rs, the test-only probe beside it and the
    threads test may name only what they need, so any other import, std path, crate, static or
    thread-local is a failure whatever it is called.
    """
    for name in ("lib.rs", "probe.rs", "abi.rs"):
        assert _sync_violations(_crate_source(name), **_rules_for(name)) == [], name
    abi = _crate_source("abi.rs")
    assert "fn unserialised_threads_hazard" in abi
    assert "#[ignore]" not in abi, "the threads test must run in CI"
    assert "fn vectors_replay_through_the_json_conversion" in abi

    # the allow-lists themselves are not a lock: no synchronisation primitive other than the one
    # OnceLock of lib.rs, the barrier of abi.rs and the probe's atomics is allowed anywhere
    allowed = set().union(
        *(r["uses"] | r["std_paths"] for r in (ABI_RULES, LIB_RULES, PROBE_RULES))
    )
    sync = {a for a in allowed if "sync" in a}
    assert sync == {
        "std::sync::OnceLock",
        "std::sync::{Arc,Barrier}",
        "std::sync::Arc",
        "std::sync::atomic::{AtomicBool,AtomicI32,AtomicPtr,AtomicUsize,Ordering}",
    }
    assert "atomic" not in " ".join(ABI_RULES["uses"] | LIB_RULES["uses"])


def test_the_checker_refuses_every_way_to_serialise_the_calls():
    """The checker above, shown on snippets: it is not a search for names, so a new spelling fails."""
    empty = dict(uses=set(), std_paths=set(), statics=set(), roots=set())
    ways = {
        "use": "use std::sync::Mutex;\nfn f() {}",
        "rwlock": "use std::sync::{Arc, RwLock};\nfn f() {}",
        "inline std path": "fn f() { let m = std::sync::Mutex::new(1); }",
        "core atomic": "fn f() { core::sync::atomic::AtomicBool::new(false); }",
        "atomic use": "use std::sync::atomic::AtomicBool;\nfn f() {}",
        "spin lock": "use std::sync::atomic::{AtomicBool, Ordering};\nstatic B: AtomicBool = AtomicBool::new(false);",
        "channel": "fn f() { let (t, r) = std::sync::mpsc::channel::<()>(); }",
        "once": "use std::sync::Once;\nfn f() {}",
        "oncelock": "use std::sync::OnceLock;\nfn f() {}",
        "other crate": "fn f() { let g = parking_lot::Mutex::new(1); }",
        "other crate by use": "use crossbeam::channel::bounded;\nfn f() {}",
        "static alone": "static GATE: u8 = 0;\nfn f() {}",
        "thread local": "thread_local! { static X: u8 = 0; }",
        "reformatted": "use  std :: sync ::\n    Mutex ;\nfn f() {}",
    }
    for name, snippet in ways.items():
        assert _sync_violations(snippet, **empty), name
    # comments and strings are not code
    quiet = 'fn f() { println!("std::sync::Mutex"); } // use std::sync::Mutex;\n/* static X */'
    assert _sync_violations(quiet, **empty) == []
    # and an allow-list entry lets exactly that through
    assert _sync_violations("use std::sync::Arc;", **{**empty, "uses": {"std::sync::Arc"}}) == []


def test_a_run_that_cannot_observe_or_scale_fails_in_ci(workflow: dict, job: dict):
    """A check that cannot do what it exists to do must fail where it is required, not pass."""
    assert job["env"] == {"DS_SPARK_REQUIRE_WITNESS": "1"}, "the job must require the witness"
    assert workflow["jobs"]["spark"] is job
    probe, abi = _crate_source("probe.rs"), _crate_source("abi.rs")

    # the witness: required means an unobservable core is a failure; GitHub's CI=true counts too
    required = _function(probe, "witness_required")
    assert 'DS_SPARK_REQUIRE_WITNESS").is_ok_and(|v| v == "1")' in required
    assert 'var("CI").is_ok_and(|v| v == "true")' in required
    judged = _function(probe, "judge")
    assert "(0, true) => Witness::Failed(" in judged and "(0, false) => Witness::Skipped" in judged
    assert "(1, _) => Witness::Failed(" in judged
    for name in (
        "an_unobservable_witness_is_a_failure_when_the_run_requires_it",
        "a_witness_that_saw_one_call_at_a_time_fails_whether_or_not_it_is_required",
        "a_witness_that_saw_two_calls_together_passes_whether_or_not_it_is_required",
    ):
        assert f"fn {name}(" in probe, name

    # the scaling check: fewer than three cores is a failure when required, and the count is logged
    assert 'var("DS_SPARK_REQUIRE_WITNESS").is_ok_and(|v| v == "1")' in _function(
        abi, "scaling_required"
    )
    plan = _function(abi, "scaling_runs")
    assert "(true, _) => Ok(true)" in plan and "(false, false) => Ok(false)" in plan
    assert "(false, true) => Err(" in plan
    assert "fn the_scaling_check_cannot_skip_when_the_run_requires_it(" in abi

    # CI shows the count and shows that exactly one test ran, each time
    run = _step(job, "unserialised_threads_hazard")["run"]
    for needle in (
        "-- --exact --nocapture unserialised_threads_hazard | tee abi-threads.log",
        'grep -qx "running 1 test" abi-threads.log',
        'grep -q "cores available to the scaling check" abi-threads.log',
        "-- --exact --nocapture spark::probe::calls_run_inside_the_core_at_the_same_moment | tee witness.log",
        'grep -qx "running 1 test" witness.log',
    ):
        assert needle in run, needle


def test_the_threads_test_rejects_a_mutex_held_across_the_call():
    """The threads tests must fail when the calls are serialised, not merely fail to crash.

    What fails them is run, not inferred: two real runs of cargo with the linked core are in the
    pull request (a mutex, a read-write lock, an atomic spin lock and a channel token, around the
    call and before it, in lib.rs and in abi.rs). What this test holds is the part that does not
    need Ada: the evidence the Rust tests demand is still demanded, in the form it was shown to
    work in, and the sentinel they read is still what the core does.
    """
    abi, lib, probe = _crate_source("abi.rs"), _crate_source("lib.rs"), _crate_source("probe.rs")

    # abi.rs: the scaling, on three or more cores, and no counter that waiting threads can fake
    runner = _function(abi, "run_threads")
    threads_test = _function(abi, "unserialised_threads_hazard")
    assert "Barrier" in runner and "Atomic" not in abi, "a waiting thread counted as inside"
    assert "if scaling_runs(cores, scaling_required()).unwrap() {" in threads_test
    assert (
        "available_parallelism" in threads_test
        and "cores available to the scaling check" in threads_test
    )
    assert re.search(r"many\s*<\s*one\s*\*\s*\(THREADS as u32 \* 3 / 4\)", threads_test)
    assert abi.count("spark::validate(&e, &tax)") == 1, "one call site, inside the timed loop"

    # lib.rs: validate publishes its verdict for exactly the length of the call to the core
    validate = _function(lib, "validate")
    order = [
        validate.index("rc: RC_NOT_RUN"),
        validate.index("probe::publish(&mut v.rc)"),
        validate.index("dsk_validate(&*e, &*tax.0, &mut v)"),
        validate.index("probe::retire(slot)"),
    ]
    assert order == sorted(order), "publish, call, retire, in that order"
    assert "const RC_NOT_RUN: i32 = 99;" in lib

    # probe.rs: the witness reads one instant, from the core's own writes, on any number of cores
    witness = _function(probe, "calls_run_inside_the_core_at_the_same_moment")
    assert "inside_together()" in witness and "judge(most, witness_required())" in witness
    assert (
        "Witness::Failed(why) => panic!" in witness
    ), "an unobservable witness fails when required"
    assert "available_parallelism" not in witness, "the witness does not depend on the core count"
    assert "validate(&e, &tax)" in witness, "through the wrapper that the probe is part of"
    together = _function(probe, "inside_together")
    assert "GENERATION" in together and together.count("inside(p)") == 2, "two passes"
    assert "% 2 == 1" in together

    # the premise: the core writes rc = BAD_INPUT first and OK last into the verdict it is handed
    body = (SPARK / "capi" / "dsk_abi.adb").read_text(encoding="utf-8")
    validate_ada = body[body.index("procedure Validate (E : C_Event") :]
    first = validate_ada.index("V := (Rc => Rc_Bad_Input")
    assert first < validate_ada.index("Convert_Object (E.Top")
    assert first < validate_ada.index("V.Rc := Rc_Ok")
    assert "rc == 99" not in lib

    # CI runs both, five times, on both runners
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    run = _step(workflow["jobs"]["spark"], "unserialised_threads_hazard")["run"]
    assert run.startswith("for i in 1 2 3 4 5; do")
    assert "--test abi -- --exact" in run and "--lib -- --exact" in run
