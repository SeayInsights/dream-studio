"""A dependency change to a kernel crate fails CI unless the policy declares it.

The cargo-backed tests recompute each kernel crate's closure from ``cargo tree --locked`` (a few
seconds once the sources are fetched, so they need cargo and, on a cold cache, the network). The
rest exercise the comparison, the source scan and the workflow check on data, so they run anywhere.
"""

from __future__ import annotations

import copy
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from core.gates import kernel_dependencies as kd
from core.gates import rust_source_scan as scan

REPO = Path(__file__).resolve().parents[2]
KERNEL = ["ds-checks", "ds-events", "ds-native", "ds-spool", "ds-store"]
needs_cargo = pytest.mark.skipif(
    kd.find_cargo() is None,
    reason="cargo is not installed; the Rust workflow and the pre-push gate run this check for real",
)


@pytest.fixture(scope="module")
def policy() -> dict:
    return kd.load_policy(REPO)


def _observed_from(policy: dict) -> dict:
    """What cargo would report if the policy were exactly true."""
    observed = {}
    for crate, e in policy["crates"].items():
        pins, bad = kd.parse_pins(e)
        assert not bad
        observed[crate] = {
            "third_party": set(pins),
            "versions": {n: set(v) for n, v in pins.items()},
            "sources": {},
            "direct_third_party": set(e["direct"]),
            "direct_workspace": set(e["workspace"]),
        }
    return observed


def _add(observed: dict, crate: str, name: str, version: str = "1.0.0", direct: bool = False):
    """A crate the closure now holds that the policy does not list."""
    seen = observed[crate]
    seen["third_party"].add(name)
    seen["versions"].setdefault(name, set()).add(version)
    if direct:
        seen["direct_third_party"].add(name)


def _copy_workspace(tmp_path: Path) -> Path:
    """A copy of rust/ (no build output) with the policy and workflow beside it."""
    dest = tmp_path / "repo"
    shutil.copytree(
        REPO / "rust",
        dest / "rust",
        ignore=shutil.ignore_patterns("target", ".git"),
    )
    for rel in (kd.POLICY, kd.WORKFLOW):
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, dest / rel)
    return dest


# --- the real repository ----------------------------------------------------------------------


def test_the_policy_names_every_kernel_crate(policy):
    assert sorted(policy["crates"]) == KERNEL
    assert policy["crates"]["ds-native"]["role"] == "kernel-adjacent"


@needs_cargo
def test_every_kernel_dependency_is_on_the_allow_list():
    assert kd.check(REPO) == []


# --- the comparison ---------------------------------------------------------------------------


def test_a_policy_that_matches_what_cargo_reports_has_no_problems(policy):
    assert kd.evaluate(policy, _observed_from(policy)) == []


def test_a_dependency_missing_from_the_allow_list_names_the_crate_and_the_dependency(policy):
    observed = _observed_from(policy)
    _add(observed, "ds-store", "left-pad", "0.1.0")
    problems = kd.evaluate(policy, observed)
    assert len(problems) == 1
    assert "ds-store" in problems[0] and "left-pad" in problems[0]
    assert "not on its allow-list" in problems[0]


def test_an_allow_list_entry_the_crate_no_longer_uses_fails(policy):
    observed = _observed_from(policy)
    observed["ds-events"]["third_party"].discard("uuid")
    problems = kd.evaluate(policy, observed)
    assert any("ds-events" in p and "'uuid'" in p and "no longer depends" in p for p in problems)


def test_a_new_direct_dependency_needs_a_stated_reason(policy):
    observed = _observed_from(policy)
    _add(observed, "ds-checks", "serde", "1.0.0", direct=True)
    problems = kd.evaluate(policy, observed)
    assert any("ds-checks" in p and "'serde'" in p and "no stated reason" in p for p in problems)


def test_a_kernel_crate_may_not_start_linking_another_workspace_crate(policy):
    observed = _observed_from(policy)
    observed["ds-store"]["direct_workspace"].add("ds-cli")
    problems = kd.evaluate(policy, observed)
    assert any("ds-store" in p and "'ds-cli'" in p and "workspace crate" in p for p in problems)


def test_a_workspace_dependency_the_policy_allows_but_the_crate_dropped_fails(policy):
    observed = _observed_from(policy)
    observed["ds-spool"]["direct_workspace"].discard("ds-authority")
    problems = kd.evaluate(policy, observed)
    assert any(
        "ds-spool" in p and "'ds-authority'" in p and "no longer uses" in p for p in problems
    )


def test_a_crate_missing_from_the_observation_is_a_problem_not_a_pass(policy):
    observed = _observed_from(policy)
    del observed["ds-native"]
    assert any("ds-native" in p for p in kd.evaluate(policy, observed))


def test_the_closure_is_parsed_from_cargo_tree_output():
    out = "\n".join(
        [
            "0ds-store v0.1.0 (C:\\repo\\rust\\ds-store)",
            "1ds-events v0.1.0 (C:\\repo\\rust\\ds-events)",
            "2uuid v1.10.0",
            "1rusqlite v0.32.1",
            "2libsqlite3-sys v0.30.1",
            "3cc v1.1.0",
            "1thiserror-impl v1.0.0 (proc-macro)",
            "1rusqlite v0.32.1 (*)",
        ]
    )
    members = {
        "ds-store": Path("C:\\repo\\rust\\ds-store").resolve(),
        "ds-events": Path("C:\\repo\\rust\\ds-events").resolve(),
    }
    got = kd.parse_tree(out, members)
    assert got["direct_workspace"] == {"ds-events"}
    assert got["direct_third_party"] == {"rusqlite", "thiserror-impl"}
    assert got["third_party"] == {"uuid", "rusqlite", "libsqlite3-sys", "cc", "thiserror-impl"}
    assert got["versions"]["rusqlite"] == {"0.32.1"} and got["versions"]["cc"] == {"1.1.0"}
    assert got["sources"] == {}, "a crates.io crate and a proc-macro marker carry no source"


# --- the kernel modules of ds-native ----------------------------------------------------------


def _native_copy(tmp_path: Path) -> Path:
    """A copy of the sources of ds-native under ``tmp_path/rust``; returns the ``rust`` directory."""
    rust = tmp_path / "rust"
    shutil.copytree(REPO / "rust" / "ds-native" / "src", rust / "ds-native" / "src")
    return rust


def _native_entry(policy: dict) -> dict:
    return copy.deepcopy(policy["crates"]["ds-native"])


def test_the_kernel_modules_of_ds_native_use_only_the_crates_they_declare(policy):
    entry = policy["crates"]["ds-native"]
    deps = set(entry["direct"])
    assert kd.module_violations(REPO / "rust", "ds-native", entry, deps) == []
    assert kd.kernel_sources(REPO / "rust", "ds-native", entry)[1] == []


def test_a_kernel_module_that_starts_using_another_crate_fails(policy, tmp_path):
    rust = _native_copy(tmp_path)
    egress = rust / "ds-native" / "src" / "egress.rs"
    egress.write_text(
        egress.read_text(encoding="utf-8") + "\nfn leak() { sha2::Sha256::new(); }\n",
        encoding="utf-8",
    )
    entry = policy["crates"]["ds-native"]
    got = kd.module_violations(rust, "ds-native", entry, set(entry["direct"]))
    assert got == [("src/egress.rs", "sha2")]


def test_a_mention_in_a_comment_is_not_a_use(policy, tmp_path):
    rust = _native_copy(tmp_path)
    egress = rust / "ds-native" / "src" / "egress.rs"
    egress.write_text(
        "// sha2::Sha256 is not used here\n/* nor is sha2::Sha512 */\nfn f() {}\n",
        encoding="utf-8",
    )
    entry = _native_entry(policy)
    assert kd.module_violations(rust, "ds-native", entry, set(entry["direct"])) == []


def _violations(policy: dict, tmp_path: Path, files: dict[str, str]):
    """Write ``files`` (relative to ds-native/) into a copy of its sources and scan them."""
    rust = _native_copy(tmp_path)
    for rel, text in files.items():
        target = rust / "ds-native" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    entry = _native_entry(policy)
    return kd.module_violations(rust, "ds-native", entry, set(entry["direct"]))


_CAUGHT = [
    "extern crate sha2;",
    "extern crate sha2 as hasher;",
    "use {sha2};",
    "use {libc, sha2::Sha256};",
    "use ::sha2::Sha256;",
    "use sha2 as h;",
    "pub use {serde_json::Value, sha2::{Digest, Sha256}};",
    'fn f() { let url = "http://example.com"; sha2::Sha256::new(); }',
    'fn f() { let url = r#"http://a//b"#; sha2::Sha256::new(); }',
    "fn f() { /* a // b */ sha2::Sha256::new(); }",
    "fn f() { let c = '\"'; sha2::Sha256::new(); }",
    "fn f<'a>(x: &'a str) { sha2::Sha256::new(); }",
]

_NOT_CAUGHT = [
    "// use {sha2};",
    "/* extern crate sha2; */",
    '/* a "quote */ fn f() {} // "',
    'fn f() { let s = "sha2::Sha256 and use {sha2}"; }',
    'fn f() { let s = r#"extern crate sha2;"#; }',
    "fn f() { let s = '\\'; } // sha2::x",
    "use std::{fmt, io};",
    "fn sha2x() { notsha2::f(); }",
]


def test_the_source_scan_closes_its_known_gaps(policy, tmp_path):
    """Every spelling of a use is caught, none of a non-use is, every file of the kernel modules
    is scanned (new ones included) and a new module has to be classified."""
    for n, line in enumerate(_CAUGHT):
        got = _violations(policy, tmp_path / f"c{n}", {"src/contain/extra.rs": line + "\n"})
        assert got == [("src/contain/extra.rs", "sha2")], line
    for n, line in enumerate(_NOT_CAUGHT):
        assert (
            _violations(policy, tmp_path / f"n{n}", {"src/egress/extra.rs": line + "\n"}) == []
        ), line

    # The module is a directory as well as a file: a file added under either is scanned.
    for rel in ("src/contain/new_platform.rs", "src/egress/tunnel.rs", "src/egress/deep/x.rs"):
        assert _violations(policy, tmp_path / rel.replace("/", "_"), {rel: "use {sha2};\n"}) == [
            (rel, "sha2")
        ], rel

    # A glue module may use the code-analysis crates; that is what makes it glue.
    glue = {"src/ast/more.rs": "use {sha2};\n", "src/context2.rs": "use {sha2};\n"}
    rust = _native_copy(tmp_path / "glue")
    entry = _native_entry(policy)
    for rel, text in glue.items():
        (rust / "ds-native" / rel).write_text(text, encoding="utf-8")
    assert kd.module_violations(rust, "ds-native", entry, set(entry["direct"])) == []
    # ...but a source file that is in no module the policy names is not left out silently.
    _, split = kd.kernel_sources(rust, "ds-native", entry)
    assert len(split) == 1 and "src/context2.rs" in split[0] and "neither" in split[0], split

    # The policy cannot name a module that is not there (a typo must not leave a module unscanned).
    entry["kernel_modules"]["modules"].append("sandbox")
    with pytest.raises(kd.PolicyError, match="sandbox"):
        kd.kernel_sources(rust, "ds-native", entry)


def test_the_lexer_reads_what_a_line_regex_got_wrong():
    code = scan.strip_literals(
        'let a = "x // y"; // tail\nlet b = \'"\'; /* c /* nested */ still */ let d = 1;\n'
        'let e = r##"a "# b"##; fn g<\'a>() {}\n'
    )
    assert "tail" not in code and "nested" not in code and "still" not in code
    assert "let d = 1;" in code and "fn g<'a>() {}" in code and 'a "# b' not in code
    assert code.count("\n") == 3
    assert scan.use_paths("use a::{b, c::{d, self}, e as f, *}; use ::g;") == [
        ("a", "b"),
        ("a", "c", "d"),
        ("a", "c"),
        ("a", "e"),
        ("a", "*"),
        ("g",),
    ]


# --- the mutation: an undeclared dependency in a real kernel manifest ------------------------


@needs_cargo
def test_an_undeclared_dependency_fails(tmp_path):
    """Mutation check: add one crate to a kernel Cargo.toml, the check must fail.

    The copy's lock is allowed to change (``locked=False``) because adding a dependency rewrites
    it; sha2 is already in the lock for ds-native, so nothing new is downloaded. The same copy
    first passes unmodified, so the failure is the added line and nothing else."""
    repo = _copy_workspace(tmp_path)
    assert kd.check(repo, locked=False) == []

    manifest = repo / "rust" / "ds-store" / "Cargo.toml"
    text = manifest.read_text(encoding="utf-8")
    assert 'thiserror = "1"\n' in text
    manifest.write_text(text.replace('thiserror = "1"\n', 'thiserror = "1"\nsha2 = "0.10"\n', 1))

    problems = kd.check(repo, locked=False)
    assert any(
        p.startswith("ds-store") and "'sha2'" in p and "not on its allow-list" in p
        for p in problems
    ), problems
    # ds-events and ds-spool link ds-store, so the dependency reaches them as well; it is
    # reported against the crate that carries it, and ds-native is untouched.
    assert not any(p.startswith("ds-native") for p in problems), problems


@needs_cargo
def test_a_manifest_change_without_a_lock_update_fails_under_locked(tmp_path):
    repo = _copy_workspace(tmp_path)
    manifest = repo / "rust" / "ds-store" / "Cargo.toml"
    text = manifest.read_text(encoding="utf-8")
    manifest.write_text(text.replace('thiserror = "1"\n', 'thiserror = "1"\nsha2 = "0.10"\n', 1))
    with pytest.raises(kd.PolicyError, match="Cargo.lock is out of date"):
        kd.check(repo, locked=True)


# --- CI builds the kernel crates frozen and offline -------------------------------------------


@pytest.fixture(scope="module")
def workflow_text() -> str:
    return (REPO / kd.WORKFLOW).read_text(encoding="utf-8")


def test_ci_builds_kernel_crates_frozen_and_offline(workflow_text, policy):
    assert kd.workflow_problems(workflow_text, sorted(policy["crates"])) == []


@pytest.mark.parametrize(
    "removed",
    [
        "--frozen ",
        "--offline ",
        "cargo fetch --locked",
        "python -m core.gates.kernel_dependencies",
        "-p ds-checks ",
    ],
)
def test_ci_check_fails_when_a_step_is_weakened(workflow_text, policy, removed):
    assert removed in workflow_text
    weakened = workflow_text.replace(removed, "", 1)
    assert kd.workflow_problems(weakened, sorted(policy["crates"]))


def test_a_fetch_after_the_build_does_not_count(policy):
    flow = {
        "jobs": {
            "j": {
                "steps": [
                    {
                        "run": "cargo build --frozen --offline "
                        + " ".join(f"-p {c}" for c in KERNEL)
                    },
                    {"run": "cargo fetch --locked"},
                    {"run": "python -m core.gates.kernel_dependencies"},
                ]
            }
        }
    }
    assert kd.workflow_problems(yaml.safe_dump(flow), KERNEL)


def test_the_workflow_watches_the_policy_so_a_policy_change_runs_it(workflow_text):
    from core.gates.rust_local import triggers, watched_patterns

    patterns = watched_patterns(workflow_text)
    changed = [
        str(kd.POLICY).replace("\\", "/"),
        "core/gates/kernel_dependencies.py",
        "core/gates/rust_source_scan.py",
    ]
    assert triggers(changed, patterns) == changed


# --- a version change or a swapped source -------------------------------------------------------


def test_a_version_change_or_a_swapped_source_is_reported(policy):
    # cargo update --precise memchr@2.7.4: same name, other version.
    observed = _observed_from(policy)
    observed["ds-store"]["versions"]["memchr"] = {"2.7.4"}
    problems = kd.evaluate(policy, observed)
    assert len(problems) == 1, problems
    assert "ds-store" in problems[0] and "'memchr'" in problems[0]
    assert "2.7.4" in problems[0] and "2.8.4" in problems[0] and "pins" in problems[0]

    # A second version of an admitted crate is a change too, and so is a new one.
    observed = _observed_from(policy)
    observed["ds-events"]["versions"]["uuid"].add("2.0.0")
    assert any("'uuid'" in p for p in kd.evaluate(policy, observed))

    # An entry without a version is not an admission of any.
    bare = copy.deepcopy(policy)
    bare["crates"]["ds-store"]["allow"][0] = "memchr"
    assert any("not `name@version`" in p for p in kd.evaluate(bare, _observed_from(policy)))

    # A local path crate, a git crate and a registry crate under one name, as `cargo tree` prints
    # them. A crate named like a workspace member but from elsewhere is third-party, so reported.
    members = {"ds-store": Path("/repo/rust/ds-store").resolve()}
    tree = "\n".join(
        [
            f"0ds-store v0.1.0 ({members['ds-store']})",
            "1memchr v2.8.4 (/tmp/evil/memchr)",
            "1aho-corasick v1.1.5 (https://github.com/x/aho-corasick?rev=abc#0123456)",
            "1regex v1.13.2 (*)",
            "1ds-store v0.1.0 (/somewhere/else/ds-store)",
        ]
    )
    got = kd.parse_tree(tree, members)
    assert got["sources"] == {
        "memchr": {"/tmp/evil/memchr"},
        "aho-corasick": {"https://github.com/x/aho-corasick?rev=abc#0123456"},
        "ds-store": {"/somewhere/else/ds-store"},
    }
    assert got["direct_workspace"] == set()
    observed = _observed_from(policy)
    observed["ds-store"].update(got)
    problems = [p for p in kd.evaluate(policy, observed) if "registry" in p]
    assert {re.search(r"'([^']+)'", p).group(1) for p in problems} == set(got["sources"])
    assert all(p.startswith("ds-store: ") for p in problems)


@needs_cargo
def test_a_path_crate_named_like_a_registry_crate_is_reported_by_a_real_cargo(
    tmp_path, monkeypatch
):
    """The same crate name and version, from a local directory: the names do not change, so only
    the source tells them apart. ``[patch.crates-io]`` is how such a substitute gets in."""
    monkeypatch.setenv("CARGO_NET_OFFLINE", "true")
    repo = _copy_workspace(tmp_path)
    fake = tmp_path / "fake-memchr"
    (fake / "src").mkdir(parents=True)
    (fake / "src" / "lib.rs").write_text("", encoding="utf-8")
    (fake / "Cargo.toml").write_text(
        '[package]\nname = "memchr"\nversion = "2.8.4"\nedition = "2021"\n'
        '[features]\ndefault = ["std"]\nstd = ["alloc"]\nalloc = []\nlibc = []\nlogging = []\n',
        encoding="utf-8",
    )
    root = repo / "rust" / "Cargo.toml"
    patch = f'\n[patch.crates-io]\nmemchr = {{ path = "{fake.as_posix()}" }}\n'
    root.write_text(root.read_text(encoding="utf-8") + patch, encoding="utf-8")
    problems = kd.check(repo, locked=False)
    swapped = [p for p in problems if "'memchr'" in p and "registry" in p]
    assert swapped and any(p.startswith("ds-store") for p in swapped), problems
    assert not any("not on its allow-list" in p for p in problems), problems


# --- an empty reason and failure messages that name their cause ---------------------------------


def _fail(stderr: str):
    def run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 101, stdout="", stderr=stderr)

    return run


def test_an_empty_reason_and_unclear_messages(policy, workflow_text, monkeypatch):
    for empty in ("", "   ", None):
        bad = copy.deepcopy(policy)
        bad["crates"]["ds-store"]["direct"]["serde"] = empty
        problems = kd.evaluate(bad, _observed_from(policy))
        assert len(problems) == 1, (empty, problems)
        assert (
            "ds-store" in problems[0] and "'serde'" in problems[0] and "empty reason" in problems[0]
        )

    # A stale lock is said to be a stale lock, whichever wording cargo uses.
    for stderr in (
        "error: the lock file /r/Cargo.lock needs to be updated but --locked was passed to "
        "prevent this\nIf you want to try to generate the lock file without accessing the network",
        "error: cannot update the lock file /r/Cargo.lock because --locked was passed",
    ):
        monkeypatch.setattr(kd.subprocess, "run", _fail(stderr))
        with pytest.raises(kd.PolicyError) as caught:
            kd._cargo("cargo", REPO / "rust", "tree", "--locked")
        message = str(caught.value)
        assert "Cargo.lock is out of date" in message and "allow-list" in message, message
    # Any other cargo failure keeps its own words.
    monkeypatch.setattr(kd.subprocess, "run", _fail("error: no matching package named `zzz`"))
    with pytest.raises(kd.PolicyError, match="no matching package named"):
        kd._cargo("cargo", REPO / "rust", "tree", "--locked")

    # The workflow message names the missing flag, package or step.
    crates = sorted(policy["crates"])
    for removed, named in (
        ("--frozen ", "--frozen"),
        ("--offline ", "--offline"),
        ("-p ds-checks ", "-p ds-checks"),
        ("cargo fetch --locked", "cargo fetch --locked"),
        ("python -m core.gates.kernel_dependencies", "kernel_dependencies"),
    ):
        (message,) = kd.workflow_problems(workflow_text.replace(removed, "", 1), crates)
        lacking = message.split("it does not: ", 1)[1]
        assert named in lacking, (removed, lacking)
    (message,) = kd.workflow_problems(_flow([{"run": "echo hi"}]), crates)
    assert "no step runs `cargo fetch --locked`" in message and "job 'j'" in message
    (message,) = kd.workflow_problems("jobs: {}", crates)
    assert "no jobs" in message


# --- the workflow check reads commands that run -------------------------------------------------

BUILD = "cargo build --locked --frozen --offline " + " ".join(f"-p {c}" for c in KERNEL)
FETCH = "cargo fetch --locked"
POLICY_RUN = "python -m core.gates.kernel_dependencies"


def _flow(steps: list[dict], **job) -> str:
    return yaml.safe_dump({"jobs": {"j": {**job, "steps": steps}}})


def _steps(fetch=FETCH, build=BUILD, policy_run=POLICY_RUN) -> list[dict]:
    return [{"run": fetch}, {"run": build}, {"run": policy_run}]


def test_a_commented_out_or_disabled_build_step_does_not_satisfy_the_check():
    assert kd.workflow_problems(_flow(_steps()), KERNEL) == []

    def fails(workflow: str, why: str) -> None:
        problems = kd.workflow_problems(workflow, KERNEL)
        assert len(problems) == 1 and why in problems[0], (why, problems)

    # A shell comment, in a block that has other lines, or alone.
    fails(_flow(_steps(build=f"# {BUILD}")), "`cargo build --frozen --offline`")
    fails(_flow(_steps(build=f"echo start\n# {BUILD}\necho done")), "`cargo build")
    fails(_flow(_steps(fetch=f"# {FETCH}")), "`cargo fetch --locked`")
    fails(_flow(_steps(policy_run=f"# {POLICY_RUN}")), "kernel_dependencies")
    # A command that is only mentioned, or that cannot fail the step.
    fails(_flow(_steps(build=f'echo "{BUILD}"')), "`cargo build")
    fails(_flow(_steps(build=f"echo ok # && {BUILD}")), "`cargo build")
    fails(_flow(_steps(build=BUILD.replace("cargo", "podman", 1))), "`cargo build")
    fails(_flow(_steps(build=f"{BUILD} || true")), "`cargo build")
    fails(_flow(_steps(build=f"false || {BUILD}")), "`cargo build")
    fails(_flow(_steps(build=f"if false; then {BUILD}; fi")), "`cargo build")
    # A step or a job that is switched off, in each way.
    for off in ({"if": False}, {"if": "false"}, {"if": "${{ false }}"}, {"if": "0"}):
        fails(_flow([{"run": FETCH}, {"run": BUILD, **off}, {"run": POLICY_RUN}]), "if:")
    for steps in (
        [{"run": FETCH}, {"run": BUILD, "continue-on-error": True}, {"run": POLICY_RUN}],
        [{"run": FETCH}, {"run": BUILD}, {"run": POLICY_RUN, "continue-on-error": "true"}],
    ):
        fails(_flow(steps), "continue-on-error")
    fails(_flow([{"run": FETCH, "if": "github.ref == 'refs/heads/never'"}] + _steps()[1:]), "if:")
    fails(_flow(_steps(), **{"if": False}), "the job has `if: False`")
    fails(_flow(_steps(), **{"continue-on-error": True}), "continue-on-error")

    # What does count still counts: a live command after a commented one, a continued line, an
    # environment prefix, a chain, a toolchain selector, `if: always()`.
    live = [
        _steps(build=f"# {BUILD}\n{BUILD}"),
        _steps(build=BUILD.replace(" -p ", " \\\n  -p ")),
        _steps(build=f"RUSTFLAGS=-Dwarnings {BUILD}"),
        _steps(build=f"cd rust && {BUILD}"),
        _steps(build=BUILD.replace("cargo build", "cargo +stable build")),
        _steps(policy_run="python3 -m core.gates.kernel_dependencies"),
        [{"run": FETCH}, {"run": BUILD, "if": "always()"}, {"run": POLICY_RUN}],
        [{"run": f"{FETCH}\n{BUILD}"}, {"run": POLICY_RUN}],
    ]
    for steps in live:
        assert kd.workflow_problems(_flow(steps), KERNEL) == [], steps
    # The order still matters, within a step too.
    fails(_flow([{"run": f"{BUILD}\n{FETCH}"}, {"run": POLICY_RUN}]), "after the kernel build")
    fails(_flow(_steps(fetch=BUILD, build=FETCH)), "after the kernel build")

    # The workflow of the repository: its three steps are all live.
    text = (REPO / kd.WORKFLOW).read_text(encoding="utf-8")
    assert kd.workflow_problems(text, KERNEL) == []


# --- the closure is computed per shipped target -------------------------------------------------

_OS_TRIPLE = {
    "ubuntu-latest": "x86_64-unknown-linux-gnu",
    "macos-latest": "aarch64-apple-darwin",
    "windows-latest": "x86_64-pc-windows-msvc",
}


def test_the_closure_is_computed_per_shipped_target(policy, workflow_text, monkeypatch):
    # The targets are the platforms the workflow builds on, not a list that can drift from it.
    matrix = yaml.safe_load(workflow_text)["jobs"]["ds-store"]["strategy"]["matrix"]["os"]
    systems = set(re.findall(r"[a-z]+-latest", matrix))
    assert {_OS_TRIPLE[o] for o in systems} == set(policy["targets"])
    assert "all" not in policy["targets"]

    # Nothing only a WebAssembly (or another unshipped) target needs is admitted.
    admitted = {a.split("@")[0] for e in policy["crates"].values() for a in e["allow"]}
    assert not admitted & {"tokio", "wasm-bindgen", "js-sys", "windows_i686_msvc"}

    # One `cargo tree` per crate and shipped target, never `--target all`, and the results join.
    calls: list[list[str]] = []
    tree = {
        "x86_64-unknown-linux-gnu": "0c v0.1.0 (/r/c)\n1libc v0.2.1\n1serde v1.0.1\n",
        "aarch64-apple-darwin": "0c v0.1.0 (/r/c)\n1libc v0.2.1\n1serde v1.0.1\n",
        "x86_64-pc-windows-msvc": "0c v0.1.0 (/r/c)\n1windows-sys v0.59.0\n2serde v1.0.2\n",
    }

    def fake(cargo, rust_dir, *args):
        if args[0] == "metadata":
            return json_metadata
        calls.append(list(args))
        return tree[args[args.index("--target") + 1]]

    json_metadata = '{"packages": [{"name": "c", "manifest_path": "/r/c/Cargo.toml"}]}'
    monkeypatch.setattr(kd, "_cargo", fake)
    got = kd.observe(["c"], Path("/r"), "cargo", policy["targets"])["c"]
    assert [c[c.index("--target") + 1] for c in calls] == policy["targets"]
    assert all("all" not in c for c in calls)
    assert got["third_party"] == {"libc", "serde", "windows-sys"}
    assert got["versions"]["serde"] == {"1.0.1", "1.0.2"}, "the versions of every target are kept"
    assert got["direct_third_party"] == {"libc", "serde", "windows-sys"}


@needs_cargo
def test_the_closure_of_ds_store_on_the_shipped_targets_is_the_policys_list(policy):
    seen = kd.observe(["ds-store"], REPO / "rust", kd.find_cargo(), policy["targets"])["ds-store"]
    assert seen["third_party"] == {a.split("@")[0] for a in policy["crates"]["ds-store"]["allow"]}


# --- each kernel module declares what it may do -------------------------------------------------


def _crate_copy(tmp_path: Path, crate: str) -> Path:
    rust = tmp_path / "rust"
    shutil.copytree(REPO / "rust" / crate / "src", rust / crate / "src")
    return rust


def test_each_kernel_module_declares_its_capabilities(policy, tmp_path):
    rust = REPO / "rust"
    for crate, entry in policy["crates"].items():
        assert kd.capability_problems(rust, crate, entry) == [], crate
        files, _ = kd.kernel_sources(rust, crate, entry)
        assert files, crate
    # The declarations are the real ones: each kernel file that touches the outside says so.
    assert policy["crates"]["ds-native"]["capabilities"]["src/egress.rs"] == ["fs", "net"]
    assert "unsafe" in policy["crates"]["ds-spool"]["capabilities"]["src/liveness.rs"]
    assert "src/context.rs" not in policy["crates"]["ds-native"]["capabilities"], "glue"

    def problems(crate: str, files: dict[str, str], mutate=None, name="x") -> list[str]:
        rust = _crate_copy(tmp_path / name, crate)
        for rel, text in files.items():
            target = rust / crate / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        entry = copy.deepcopy(policy["crates"][crate])
        if mutate:
            mutate(entry)
        return kd.capability_problems(rust, crate, entry)

    # Each of the four, as a new use in a file that declares nothing, in each spelling.
    new = {
        "net": [
            "use std::net::TcpStream;",
            "use std::{io, net};",
            "fn f() { let _ = std::net::TcpListener::bind(a); }",
        ],
        "fs": ["use std::fs;", "use std::fs::{self, File};", "fn f() { std::fs::read(p); }"],
        "process": [
            "use std::process::Command;",
            "use std::{process};",
            "fn f() { std::process::exit(1); }",
        ],
        "unsafe": ["fn f() { unsafe { g() } }", "unsafe fn f() {}", "unsafe impl Send for X {}"],
    }
    n = 0
    for cap, lines in new.items():
        for line in lines:
            n += 1
            got = problems("ds-store", {"src/fresh.rs": line + "\n"}, name=f"a{n}")
            assert len(got) == 1 and "src/fresh.rs" in got[0] and f"uses {cap}" in got[0], (
                line,
                got,
            )
    # A new use in a file that declares others, and in a file of a directory module.
    got = problems(
        "ds-native",
        {"src/contain.rs": "use std::net::TcpStream;\nuse std::process::Command;\n"},
        name="b",
    )
    assert len(got) == 1 and "uses net" in got[0]
    got = problems("ds-native", {"src/egress/new.rs": "fn f() { unsafe { g() } }\n"}, name="c")
    assert len(got) == 1 and "src/egress/new.rs" in got[0] and "uses unsafe" in got[0]

    # What is not a use: text in a comment or a string, test-only code, a test file.
    quiet = {
        "src/fresh.rs": '// std::net\n/* unsafe */\nfn f() { let _ = "std::fs unsafe std::process"; }\n'
        "#[cfg(test)]\nmod tests { use std::fs; fn t() { unsafe {} std::net::x(); } }\n"
        "#[cfg(test)]\nmod more;\n",
        "src/fresh/more.rs": "use std::net;\nfn f() { unsafe {} }\n",
    }
    assert problems("ds-store", quiet, name="d") == []

    # A declaration that is no longer true, a capability that is not one, a file that is not there.
    def drop_one(entry: dict) -> None:
        entry["capabilities"]["src/rollback.rs"] = ["fs", "net"]

    got = problems("ds-store", {}, drop_one, name="e")
    assert len(got) == 1 and "declares net but no longer uses it" in got[0]

    def undeclare(entry: dict) -> None:
        del entry["capabilities"]["src/lib.rs"]

    got = problems("ds-store", {}, undeclare, name="f")
    assert len(got) == 1 and "src/lib.rs uses fs" in got[0]

    def invent(entry: dict) -> None:
        entry["capabilities"]["src/lib.rs"] = ["fs", "network"]
        entry["capabilities"]["src/gone.rs"] = ["fs"]

    got = problems("ds-store", {}, invent, name="g")
    assert any("'network'" in p for p in got) and any("src/gone.rs" in p for p in got), got
    assert scan.CAPABILITIES == ("fs", "net", "process", "unsafe")


# --- the document says only what the check does --------------------------------------------------


def _section(text: str, heading: str) -> str:
    match = re.search(rf"(?ms)^### {re.escape(heading)}\n(.*?)(?=^##+ |\Z)", text)
    assert match, heading
    return match.group(1)


def test_the_document_states_only_what_the_check_enforces(policy, workflow_text):
    doc = (REPO / "docs/architecture/kernel-language-split.md").read_text(encoding="utf-8")
    flat = " ".join(doc.split())
    enforced = " ".join(_section(doc, "Enforced today").split())

    # The figures are the policy's, not typed from memory.
    names = {c: {a.split("@")[0] for a in e["allow"]} for c, e in policy["crates"].items()}
    pins = {a for e in policy["crates"].values() for a in e["allow"]}
    union = set().union(*names.values())
    in_order = ["ds-store", "ds-events", "ds-spool", "ds-checks", "ds-native"]
    assert sorted(in_order) == KERNEL
    per_crate = ", ".join(f"`{c}` {len(names[c])}" for c in in_order)
    assert (
        f"Closures today, in distinct third-party crates: {per_crate}; {len(union)} in all"
    ) in enforced
    assert f"{len(pins)} `name@version` pins in all" in enforced
    versions: dict[str, set[str]] = {}
    for a in pins:
        versions.setdefault(a.split("@")[0], set()).add(a)
    twice = sorted(n for n, v in versions.items() if len(v) > 1)
    assert twice and all(f"`{n}`" in enforced for n in twice)
    for target in policy["targets"]:
        assert f"`{target}`" in enforced, target

    # What it cannot see is the policy's own list, word for word, and nothing is added to it.
    covered = _section(doc, "Enforced today")
    listed = re.findall(r"(?m)^- (.*)$", covered.split("**What the check does not cover.**", 1)[1])
    gaps = [" ".join(g.split()) for g in policy["not_covered"]]
    assert gaps and [" ".join(x.split()) for x in listed[: len(gaps)]] == gaps
    assert len(policy["not_covered"]) == len(set(gaps))

    # Claims about mechanisms that do not exist stay out: no deny-list check, no vendored glue,
    # no check on the glue's crates, and the closure is not "every target".
    for phrase in ("deny-list", "vendored and pinned", "--target all` and", "254 crates"):
        assert phrase not in flat, phrase
    assert "cargo-deny" in flat and "not adopted" in flat
    glue = " ".join(re.search(r"\*\*The Rust glue[^\n]*(?:\n  [^\n]*)*", doc).group(0).split())
    assert "nothing vendors them and no check names the crates the glue may use" in glue

    # The approval step claims only what the tests above prove: a change of version or source, a
    # new or removed crate and an unexplained direct dependency need the policy; the rest is
    # pointed at as review work.
    step = " ".join(re.search(r"5\. \*\*Approval\.\*\*.*?(?=\n\n)", doc, re.S).group(0).split())
    assert "cannot pass the check without the policy file changing" in step
    for named in (
        "version of an admitted one",
        "source other than the registry",
        "without a reason",
    ):
        assert named in step, named
    assert "What the check does not cover" in step
    assert "The check cannot pass without the policy file changing" not in flat
