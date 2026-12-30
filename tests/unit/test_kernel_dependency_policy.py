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
from core.gates import kernel_workflow as kd_workflow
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
            "workspace_closure": set(e["workspace_closure"]),
        }
    return observed


def _add(observed: dict, crate: str, name: str, version: str = "1.0.0", direct: bool = False):
    """A crate the closure now holds that the policy does not list."""
    seen = observed[crate]
    seen["third_party"].add(name)
    seen["versions"].setdefault(name, set()).add(version)
    if direct:
        seen["direct_third_party"].add(name)


def _copy_workspace(tmp_path: Path, patches: tuple[str, ...] = ()) -> Path:
    """A copy of rust/ (no build output) with the policy and workflow beside it. ``patches`` are
    the crates the copy of the policy allows a ``[patch]`` for."""
    dest = tmp_path / "repo"
    shutil.copytree(
        REPO / "rust",
        dest / "rust",
        ignore=shutil.ignore_patterns("target", ".git"),
    )
    for rel in (kd.POLICY, kd.WORKFLOW):
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, dest / rel)
    if patches:
        policy_file = dest / kd.POLICY
        text = policy_file.read_text(encoding="utf-8")
        assert "\npatches: []\n" in text
        policy_file.write_text(
            text.replace("\npatches: []\n", f"\npatches: [{', '.join(patches)}]\n"),
            encoding="utf-8",
        )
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
    shutil.copy2(REPO / "rust" / "ds-native" / "Cargo.toml", rust / "ds-native" / "Cargo.toml")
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

    # A kernel file cannot pull in source the file list does not show: #[path], include!, a build
    # script, and a target whose source is outside src/. (include_str! is data, not code.)
    def native(tmp: Path, files: dict[str, str], manifest: str = "") -> tuple[Path, list[str]]:
        root = _native_copy(tmp)
        for rel, text in files.items():
            target = root / "ds-native" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                text + (target.read_text(encoding="utf-8") if target.exists() else ""),
                encoding="utf-8",
            )
        if manifest:
            cargo = root / "ds-native" / "Cargo.toml"
            cargo.write_text(cargo.read_text(encoding="utf-8") + manifest, encoding="utf-8")
        return root, kd.kernel_sources(root, "ds-native", _native_entry(policy))[1]

    for n, (rel, line) in enumerate(
        [
            ("src/egress.rs", '#[path = "context.rs"]\nmod hidden;\n'),
            ("src/contain/unix.rs", '#[path = "../../../ds-store/src/lib.rs"] mod x;\n'),
            ("src/contain.rs", 'include!("context.rs");\n'),
            ("src/lib.rs", 'include ! ("context.rs");\n'),
            ("src/egress.rs", '#[cfg_attr(unix, path = "context.rs")]\nmod hidden;\n'),
            ("src/egress.rs", '#![cfg_attr(all(), path = "context.rs")]\n'),
            ("src/egress.rs", 'use core::include as inc;\ninc!("context.rs");\n'),
            ("src/egress.rs", 'use std::{self as s};\ns::include!("context.rs");\n'),
        ]
    ):
        _, got = native(tmp_path / f"redirect{n}", {rel: line})
        assert len(got) == 1 and rel in got[0] and "#[path] or include!" in got[0], (rel, got)
    # include_str! and include_bytes! embed a file the scan does not read: it has to be a literal
    # path to a file of the crate (relative to the file that names it), however it is spelled.
    for n, line in enumerate(
        [
            'const X: &str = include_str!("../Cargo.toml");',
            'const X: &[u8] = include_bytes!("data.bin");',
            'const X: &str = include_str!(r"../Cargo.toml");',
            'const X: &str = std::include_str!{"../Cargo.toml"};',
            '// include_str!("../../ds-store/Cargo.toml")',
            'const X: &str = "include_str!(\\"../../x\\")";',
        ]
    ):
        _, got = native(tmp_path / f"data{n}", {"src/egress.rs": line + "\n"})
        assert got == [], (line, got)
    _, got = native(
        tmp_path / "deep",
        {"src/contain/unix.rs": 'const X: &str = include_str!("../../Cargo.toml");\n'},
    )
    assert got == [], "from src/contain/ that is still the crate"
    for n, (text, why) in enumerate(
        [
            (
                'use core::include_str as i;\nconst X: &str = i!("../../ds-store/Cargo.toml");',
                "include_str!",
            ),
            (
                'use std::include_bytes as a;\nuse a as b;\nconst X: &[u8] = b!("/etc/x");',
                "absolute path",
            ),
            ("use std::include_str as i;\nconst X: &str = i!(PATH);", "not a plain string literal"),
        ]
    ):
        _, got = native(tmp_path / f"alias-inc{n}", {"src/egress.rs": text + "\n"})
        assert len(got) == 1 and "src/egress.rs" in got[0] and why in got[0], (text, got)
    for n, (line, why) in enumerate(
        [
            ('include_str!("../../ds-store/Cargo.toml")', "reaches outside the crate"),
            ('include_bytes!("../../../x")', "reaches outside the crate"),
            ('std::include_str!("../../ds-store/Cargo.toml")', "reaches outside the crate"),
            ('include_str!(r#"../../ds-store/x"#)', "reaches outside the crate"),
            ('include_str!("..\\\\..\\\\ds-store\\\\x")', "reaches outside the crate"),
            ('include_str!("a/../../../x")', "reaches outside the crate"),
            ('include_str!("/etc/passwd")', "absolute path"),
            ('include_str!("C:\\\\x")', "absolute path"),
            ('include_str!(concat!(env!("OUT_DIR"), "/x"))', "not a plain string literal"),
            ("include_str!(PATH)", "not a plain string literal"),
            ('include_bytes!(concat!("..", "/x"))', "not a plain string literal"),
        ]
    ):
        _, got = native(tmp_path / f"inc{n}", {"src/egress.rs": f"const X: &str = {line};\n"})
        assert len(got) == 1 and "src/egress.rs" in got[0] and why in got[0], (line, got)
    _, got = native(tmp_path / "glue-redirect", {"src/context.rs": '#[path = "x.rs"]\nmod y;\n'})
    assert got == [], "a glue file is not scanned, so it may do as it likes"

    root, got = native(
        tmp_path / "build", {"build.rs": "use std::process::Command;\nfn main() {}\n"}
    )
    assert got == []
    found = kd.capability_problems(root, "ds-native", _native_entry(policy))
    assert len(found) == 1 and "kernel file build.rs uses process" in found[0], found
    root, got = native(
        tmp_path / "named", {"gen.rs": "fn main() {}\n"}, manifest="[package.metadata]\n"
    )
    cargo = root / "ds-native" / "Cargo.toml"
    cargo.write_text(
        cargo.read_text(encoding="utf-8").replace(
            "publish = false", 'publish = false\nbuild = "gen.rs"', 1
        ),
        encoding="utf-8",
    )
    (root / "ds-native" / "gen.rs").write_text("use std::net::TcpStream;\n", encoding="utf-8")
    assert any(
        "gen.rs uses net" in p
        for p in kd.capability_problems(root, "ds-native", _native_entry(policy))
    )
    _, got = native(
        tmp_path / "libpath", {}, manifest='[[bin]]\nname = "x"\npath = "../elsewhere/main.rs"\n'
    )
    assert len(got) == 1 and "outside src/" in got[0] and "../elsewhere/main.rs" in got[0], got

    # A path that starts with src/ and leaves it again, with either separator, is outside it too;
    # one that only winds about inside it is not.
    for n, (path, outside) in enumerate(
        [
            ("src/../x/lib.rs", True),
            ("src/../../x/lib.rs", True),
            ("src\\\\..\\\\x\\\\lib.rs", True),
            ("src/./../x.rs", True),
            ("/src/lib.rs", True),
            ("./src/lib.rs", False),
            ("src/a/../lib.rs", False),
            ("src\\\\lib.rs", False),
        ]
    ):
        root = _native_copy(tmp_path / f"manifest{n}")
        cargo = root / "ds-native" / "Cargo.toml"
        cargo.write_text(
            cargo.read_text(encoding="utf-8").replace('path = "src/lib.rs"', f'path = "{path}"', 1),
            encoding="utf-8",
        )
        got = kd.kernel_sources(root, "ds-native", _native_entry(policy))[1]
        assert bool(got) is outside, (path, got)
        assert not outside or (
            "outside src/" in got[0] and path.replace("\\\\", "\\") in got[0]
        ), got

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


def test_the_workflow_watches_the_policy_so_a_policy_change_runs_it(workflow_text):
    from core.gates.rust_local import triggers, watched_patterns

    patterns = watched_patterns(workflow_text)
    changed = [
        str(kd.POLICY).replace("\\", "/"),
        "core/gates/kernel_dependencies.py",
        "core/gates/kernel_workflow.py",
        "core/gates/rust_source_scan.py",
        "docs/architecture/kernel-language-split.md",
        "tests/unit/test_kernel_dependency_policy.py",
    ]
    assert triggers(changed, patterns) == changed


# --- a version change or a swapped source -------------------------------------------------------


def test_a_version_change_or_a_swapped_source_is_reported(policy, tmp_path, monkeypatch):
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

    # A workspace crate is not third-party, so the closure does not list it: the set of them is
    # pinned, a member may not carry a registry crate's name, and a kernel crate may only reach
    # the workspace crates it names.
    real = {n: Path("/r") / n for n in policy["workspace_members"]}
    assert kd.member_problems(policy, real) == []
    problems = kd.member_problems(policy, {**real, "memchr": Path("/r/memchr")})
    assert len(problems) == 2, problems
    assert any("'memchr' is not in workspace_members" in p for p in problems)
    assert any("name of the registry crate 'memchr' (2.8.4)" in p for p in problems)
    gone = {n: d for n, d in real.items() if n != "ds-golden"}
    assert any(
        "names 'ds-golden', which rust/ no longer has" in p
        for p in kd.member_problems(policy, gone)
    )
    observed = _observed_from(policy)
    observed["ds-store"]["workspace_closure"] = {"memchr"}
    assert any(
        "ds-store: reaches the workspace crate 'memchr'" in p for p in kd.evaluate(policy, observed)
    )
    observed = _observed_from(policy)
    observed["ds-spool"]["workspace_closure"].discard("ds-store")
    assert any("workspace_closure names 'ds-store'" in p for p in kd.evaluate(policy, observed))

    # A source replacement or a patch hands cargo other code under an admitted name; `cargo tree`
    # prints nothing for it, so the files that ask for it are read.
    def configured(tmp: Path, config: str = "", manifest: str = "") -> list[str]:
        (tmp / "rust" / ".cargo").mkdir(parents=True)
        if config:
            (tmp / "rust" / ".cargo" / "config.toml").write_text(config, encoding="utf-8")
        (tmp / "rust" / "Cargo.toml").write_text(
            "[workspace]\nmembers = []\n" + manifest, encoding="utf-8"
        )
        return kd.source_config_problems(tmp, tmp / "rust", policy)

    assert configured(tmp_path / "clean") == []
    got = configured(
        tmp_path / "source",
        '[source.crates-io]\nreplace-with = "mirror"\n[source.mirror]\nregistry = "https://x.invalid"\n',
    )
    assert len(got) == 1 and "rust/.cargo/config.toml sets `source`" in got[0], got
    assert any(
        "sets `patch`" in p
        for p in configured(tmp_path / "cp", "[patch.crates-io]\nmemchr = { path = 'x' }\n")
    )
    assert any("sets `paths`" in p for p in configured(tmp_path / "paths", 'paths = ["../x"]\n'))
    got = configured(tmp_path / "manifest", manifest='[patch.crates-io]\nmemchr = { path = "x" }\n')
    assert got == [
        f"rust/Cargo.toml patches 'memchr' (crates-io); add it to `patches` in {kd.POLICY_NAME} if that is intended"
    ]
    allowed = {**policy, "patches": ["memchr"]}
    (tmp_path / "manifest" / "rust" / "Cargo.toml").write_text(
        '[patch.crates-io]\nmemchr = { path = "x" }\n', encoding="utf-8"
    )
    assert (
        kd.source_config_problems(tmp_path / "manifest", tmp_path / "manifest" / "rust", allowed)
        == []
    )
    assert any(
        "[replace]" in p
        for p in configured(
            tmp_path / "rep", manifest='[replace]\n"memchr:2.8.4" = { path = "x" }\n'
        )
    )

    # What runs in place of the compiler, the linker or a test binary, another registry, and the
    # environment cargo hands every build script are refused too, wherever the table is spelled.
    for n, (config, key) in enumerate(
        [
            ('[registries.mine]\nindex = "https://x.invalid"\n', "registries"),
            ('[env]\nRUSTC_BOOTSTRAP = "1"\n', "env"),
            ('include = ["extra.toml"]\n', "include"),
            ('[http]\nproxy = "http://x.invalid"\n', "http"),
            (
                '[target.x86_64-unknown-linux-gnu.mylib]\nrustc-link-lib = ["x"]\n',
                "target.x86_64-unknown-linux-gnu.mylib",
            ),
            ('[build]\nrustc-wrapper = "w"\n', "build.rustc-wrapper"),
            ('[build]\nrustc-workspace-wrapper = "w"\n', "build.rustc-workspace-wrapper"),
            ('[build]\nrustc = "r"\n', "build.rustc"),
            ('[build]\nrustdoc = "r"\n', "build.rustdoc"),
            ('[build]\nrustflags = ["-C", "x"]\n', "build.rustflags"),
            (
                '[target.x86_64-unknown-linux-gnu]\nlinker = "l"\n',
                "target.x86_64-unknown-linux-gnu.linker",
            ),
            ("[target.'cfg(unix)']\nrunner = \"r\"\n", "target.cfg(unix).runner"),
            (
                '[target.aarch64-apple-darwin]\nrustflags = ["-x"]\n',
                "target.aarch64-apple-darwin.rustflags",
            ),
        ]
    ):
        got = configured(tmp_path / f"cfg{n}", config)
        assert len(got) == 1 and f"sets `{key}`" in got[0], (config, got)
    # ...and the same in the config of the repository root, with or without the extension.
    for n, name in enumerate([".cargo/config.toml", ".cargo/config"]):
        root = tmp_path / f"root{n}"
        (root / "rust").mkdir(parents=True)
        (root / "rust" / "Cargo.toml").write_text("[workspace]\nmembers = []\n", encoding="utf-8")
        (root / name).parent.mkdir(parents=True)
        (root / name).write_text('[build]\nrustc-wrapper = "w"\n', encoding="utf-8")
        got = kd.source_config_problems(root, root / "rust", policy)
        assert len(got) == 1 and f"{name} sets `build.rustc-wrapper`" in got[0], got
    # A config that only tunes the build is not a source of code.
    assert (
        configured(
            tmp_path / "tune", "[build]\njobs = 2\n[net]\nretry = 3\n[term]\ncolor = 'never'\n"
        )
        == []
    )

    # The config is read before cargo runs: a config that breaks cargo is reported as the config,
    # not as whatever cargo says about it (or not at all when cargo is not even installed).
    fake = tmp_path / "broken"
    (fake / "rust" / ".cargo").mkdir(parents=True)
    (fake / "rust" / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["not-there"]\n', encoding="utf-8"
    )
    (fake / "rust" / ".cargo" / "config.toml").write_text(
        '[source.crates-io]\nreplace-with = "mirror"\n', encoding="utf-8"
    )
    (fake / kd.POLICY).parent.mkdir(parents=True)
    shutil.copy2(REPO / kd.POLICY, fake / kd.POLICY)

    def no_cargo(*args, **kwargs):
        raise AssertionError("cargo ran before the config was read")

    monkeypatch.setattr(kd, "find_cargo", no_cargo)
    monkeypatch.setattr(kd, "workspace_members", no_cargo)
    got = kd.check(fake)
    assert len(got) == 1 and "rust/.cargo/config.toml sets `source`" in got[0], got


@needs_cargo
def test_a_workspace_member_named_like_a_registry_crate_is_refused_by_a_real_cargo(
    tmp_path, monkeypatch
):
    """A member named ``memchr``, patched in for the registry crate: cargo prints it as a path
    crate of the workspace, so it used to vanish from the closure and the check asked only to
    drop the five ``memchr`` pins. Dropping them must not make it pass."""
    monkeypatch.setenv("CARGO_NET_OFFLINE", "true")
    repo = _copy_workspace(tmp_path, patches=("memchr",))
    fake = repo / "rust" / "memchr"
    (fake / "src").mkdir(parents=True)
    (fake / "src" / "lib.rs").write_text("", encoding="utf-8")
    (fake / "Cargo.toml").write_text(
        '[package]\nname = "memchr"\nversion = "2.8.4"\nedition = "2021"\n'
        '[features]\ndefault = ["std"]\nstd = ["alloc"]\nalloc = []\nlibc = []\nlogging = []\n',
        encoding="utf-8",
    )
    root = repo / "rust" / "Cargo.toml"
    text = root.read_text(encoding="utf-8")
    assert 'members = ["ds-golden",' in text
    root.write_text(
        text.replace('members = ["ds-golden",', 'members = ["memchr", "ds-golden",', 1)
        + '\n[patch.crates-io]\nmemchr = { path = "memchr" }\n',
        encoding="utf-8",
    )
    problems = kd.check(repo, locked=False)
    assert any(
        "workspace crate 'memchr' is not in workspace_members" in p for p in problems
    ), problems
    assert any("name of the registry crate 'memchr'" in p for p in problems), problems

    # The five pins gone, as the old message asked: still refused.
    policy_file = repo / kd.POLICY
    lines = policy_file.read_text(encoding="utf-8").splitlines(keepends=True)
    policy_file.write_text(
        "".join(line for line in lines if "- memchr@" not in line), encoding="utf-8"
    )
    problems = kd.check(repo, locked=False)
    assert any(
        "workspace crate 'memchr' is not in workspace_members" in p for p in problems
    ), problems
    assert any("reaches the workspace crate 'memchr'" in p for p in problems), problems


@needs_cargo
def test_a_path_crate_named_like_a_registry_crate_is_reported_by_a_real_cargo(
    tmp_path, monkeypatch
):
    """The same crate name and version, from a local directory: the names do not change, so only
    the source tells them apart. ``[patch.crates-io]`` is how such a substitute gets in."""
    monkeypatch.setenv("CARGO_NET_OFFLINE", "true")
    repo = _copy_workspace(tmp_path, patches=("memchr",))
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

    for odd in (5, ["why"]):
        bad = copy.deepcopy(policy)
        bad["crates"]["ds-store"]["direct"]["serde"] = odd
        (message,) = kd.evaluate(bad, _observed_from(policy))
        assert "not text" in message and "empty" not in message, message

    # The policy lists a dependency as direct that the crate does not have.
    extra = copy.deepcopy(policy)
    extra["crates"]["ds-store"]["direct"]["itoa"] = "formatting"
    problems = kd.evaluate(extra, _observed_from(policy))
    assert any("lists 'itoa' as direct, but it is not" in p for p in problems), problems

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
        assert (REPO / "rust" / "Cargo.lock").as_posix() in message, "the lock of the directory run"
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
    (message,) = kd.workflow_problems(
        workflow_text.replace("  ds-store:\n", "  other:\n", 1), crates
    )
    assert "has no job 'ds-store'" in message
    (message,) = kd.workflow_problems(
        workflow_text.replace("run: cargo fetch --locked", "run: echo hi"), crates
    )
    assert "no step runs `cargo fetch --locked` as a command of its own" in message


# --- the workflow check reads commands that run -------------------------------------------------

BUILD = "cargo build --locked --frozen --offline " + " ".join(f"-p {c}" for c in KERNEL).replace(
    "-p ds-checks -p ds-events -p ds-native -p ds-spool -p ds-store",
    "-p ds-store -p ds-events -p ds-spool -p ds-checks -p ds-native",
)
FETCH = "cargo fetch --locked"
POLICY_RUN = "python -m core.gates.kernel_dependencies"
STEP_HEAD = "      - name: Build the kernel crates frozen and offline\n"
RUN_BUILD = f"        run: {BUILD}\n"
RUN_POLICY = f"        run: {POLICY_RUN}\n"
RUN_FETCH = f"        run: {FETCH}\n"


def _mutations(base: str) -> dict[str, str]:
    """The real workflow, damaged in one way each: every one must fail the check."""

    def sub(old: str, new: str) -> str:
        assert base.count(old) == 1, old
        return base.replace(old, new, 1)

    def build(run: str) -> str:
        return sub(RUN_BUILD, run)

    def step(extra: str) -> str:
        return sub(STEP_HEAD, STEP_HEAD + extra)

    def block(script: str) -> str:
        body = "".join(f"          {line}\n" for line in script.splitlines())
        return build("        run: |\n" + body)

    job = "    timeout-minutes: 60\n"
    checkout = "      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0\n"

    # The workflow also lists `**/.cargo/**` and `.cargo/config*`, in case GitHub's filter does not
    # match a dot-directory; the model of the filter does, so those lines hide a missing `.cargo/**`.
    nb = base.replace('      - "**/.cargo/**"\n', "").replace('      - ".cargo/config*"\n', "")
    cargo_head, _, cargo_tail = nb.rpartition('      - ".cargo/**"\n')  # the last one: pull_request

    def other_step(run: str) -> str:
        """A step of its own, ahead of the kernel steps, that runs ``run``."""
        return sub(checkout, checkout + f"      - name: Other\n        run: {run}\n")

    def in_job(extra: str) -> str:
        return sub(job, job + extra)

    m = {
        "build commented out": build(f"        # run: {BUILD}\n        run: echo hi\n"),
        "build commented in a block": block(f"echo start\n# {BUILD}\necho done"),
        "build echoed": build(f"        run: echo {BUILD}\n"),
        "build quoted in echo": build(f'        run: echo "{BUILD}"\n'),
        "build after a comment on the same line": block(f"echo ok # && {BUILD}"),
        "build || true": build(f"        run: {BUILD} || true\n"),
        "true || build": build(f"        run: true || {BUILD}\n"),
        "build then true": build(f"        run: {BUILD} ; true\n"),
        "false && build": build(f"        run: false && {BUILD}\n"),
        "build piped": build(f"        run: {BUILD} | cat\n"),
        "build redirected": build(f"        run: {BUILD} > out.txt\n"),
        "build backgrounded": build(f"        run: {BUILD} &\n"),
        "build with an expansion": build(f"        run: {BUILD} $EXTRA\n"),
        "exit 0 before the build": block(f"exit 0\n{BUILD}"),
        "return before the build": block(f"return 0\n{BUILD}"),
        "set +e before the build": block(f"set +e\n{BUILD}"),
        "build in if false": block(f"if false; then\n  {BUILD}\nfi"),
        "build in a while loop": block(f"while false; do\n  {BUILD}\ndone"),
        "build in a case": block(f"case x in\n  x)\n    {BUILD}\n    ;;\nesac"),
        "exit after a semicolon before the build": block(f"echo a; exit 0\n{BUILD}"),
        "exit in an if before the build": block(f"if true; then exit 0; fi\n{BUILD}"),
        "exit after && before the build": block(f"true && exit 0\n{BUILD}"),
        "trap before the build": block(f"trap 'exit 0' EXIT\n{BUILD}"),
        "return in a function before the build": block(f"f() {{ return 0; }}\n{BUILD}"),
        "set +e after && before the build": block(f"true && set +e\n{BUILD}"),
        "set +e in an if before the build": block(f"if true; then set +e; fi\n{BUILD}"),
        "export before the build": block(f"export CARGO_NET_OFFLINE=false\n{BUILD}"),
        "unset before the build": block(f"unset CARGO_NET_OFFLINE\n{BUILD}"),
        "ulimit before the build": block(f"ulimit -n 1\n{BUILD}"),
        "shopt before the build": block(f"shopt -s expand_aliases\n{BUILD}"),
        "alias before the build": block(f"alias cargo=true\n{BUILD}"),
        "function cargo before the build": block(f"cargo() {{ :; }}\n{BUILD}"),
        "cd before the build": block(f"cd ..\n{BUILD}"),
        # A comment that ends in a backslash continues nothing: bash runs the next line.
        "export after a comment ending in a backslash": block(
            f"# note \\\nexport CARGO_NET_OFFLINE=false\n{BUILD}"
        ),
        "cd after a comment ending in a backslash": block(f"# note \\\ncd ..\n{BUILD}"),
        "function cargo after a comment ending in a backslash": block(
            f"# note \\\ncargo() {{ :; }}\n{BUILD}"
        ),
        "alias after a comment ending in a backslash": block(
            f"# note \\\nalias cargo=true\n{BUILD}"
        ),
        "a command after a trailing comment ending in a backslash": block(
            f"{BUILD} # note \\\nexport CARGO_NET_OFFLINE=false"
        ),
        "a # inside a word is not a comment": build(
            f"        run: {BUILD.replace('--offline', '--offline#x')}\n"
        ),
        "source before the build": block(f"source ./env.sh\n{BUILD}"),
        "eval before the build": block(f"eval 'x=1'\n{BUILD}"),
        "echo before the build": block(f"echo building\n{BUILD}"),
        "echo after the build": block(f"{BUILD}\necho built"),
        "multi-line echo before the build": block(f'echo "a\nb"\n{BUILD}'),
        "fetch and build in one step": sub(
            RUN_BUILD, f"        run: |\n          {FETCH}\n          {BUILD}\n"
        ).replace("      - name: Fetch the locked dependencies\n" + RUN_FETCH + "\n", ""),
        "policy step with another command": sub(
            RUN_POLICY, f"        run: |\n          echo x\n          {POLICY_RUN}\n"
        ),
        "job container": in_job("    container: ubuntu:22.04\n"),
        "job services": in_job("    services:\n      db:\n        image: x\n"),
        "build in a heredoc": block(f"cat <<EOF\n{BUILD}\nEOF"),
        "build in a function never called": block(f"f() {{\n  {BUILD}\n}}"),
        "build in a group": block(f"{{\n  {BUILD}\n}}"),
        "build in a multi-line string": block(f'echo "start\n{BUILD}\nend"'),
        "build --help": build(f"        run: {BUILD} --help\n"),
        "build --manifest-path": build(f"        run: {BUILD} --manifest-path ../x/Cargo.toml\n"),
        "build --workspace --exclude": build(
            f"        run: {BUILD} --workspace --exclude ds-store\n"
        ),
        "build without one crate": build(f"        run: {BUILD.replace(' -p ds-native', '')}\n"),
        "build without --frozen": build(f"        run: {BUILD.replace(' --frozen', '')}\n"),
        "build without --offline": build(f"        run: {BUILD.replace(' --offline', '')}\n"),
        "build of another tool": build(f"        run: podman {BUILD[6:]}\n"),
        "build with an env prefix": build(f"        run: CARGO_NET_OFFLINE=false {BUILD}\n"),
        "build step if false": step("        if: false\n"),
        "build step if ${{ false }}": step("        if: ${{ false }}\n"),
        "build step if 'false'": step("        if: 'false'\n"),
        "build step if always() && false": step("        if: always() && false\n"),
        "build step if failure()": step("        if: failure()\n"),
        "build step if success() || true": step("        if: success() || true\n"),
        "build step continue-on-error true": step("        continue-on-error: true\n"),
        "build step continue-on-error expression": step("        continue-on-error: ${{ true }}\n"),
        "build step continue-on-error yes": step("        continue-on-error: yes\n"),
        "build step custom shell": step("        shell: cat {0}\n"),
        "build step python shell": step("        shell: python {0}\n"),
        "build step timeout 0": step("        timeout-minutes: 0\n"),
        "build step env offline off": step("        env:\n          CARGO_NET_OFFLINE: 'false'\n"),
        "build step env wrapper": step("        env:\n          RUSTC_WRAPPER: 'true'\n"),
        "build step in another directory": step("        working-directory: .\n"),
        "build step env PATH": step("        env:\n          PATH: /evil\n"),
        "build step env HOME": step("        env:\n          HOME: /evil\n"),
        "build step env LD_PRELOAD": step("        env:\n          LD_PRELOAD: /evil.so\n"),
        "build step env BASH_ENV": step("        env:\n          BASH_ENV: /evil.sh\n"),
        "build step env GIT_CONFIG_COUNT": step("        env:\n          GIT_CONFIG_COUNT: '1'\n"),
        "build step env as an expression": step("        env: ${{ fromJSON('{}') }}\n"),
        "job env PATH": in_job("    env:\n      PATH: /evil\n"),
        "job env LD_PRELOAD": in_job("    env:\n      LD_PRELOAD: /evil.so\n"),
        "workflow env PATH": base.replace("env:\n  FORCE_", "env:\n  PATH: /evil\n  FORCE_", 1),
        "workflow env BASH_ENV": base.replace(
            "env:\n  FORCE_", "env:\n  BASH_ENV: /evil.sh\n  FORCE_", 1
        ),
        "another step writes GITHUB_ENV": other_step('echo "PATH=/evil" >> "$GITHUB_ENV"'),
        "another step writes GITHUB_PATH": other_step("echo /evil >> $GITHUB_PATH"),
        "another step writes a cargo config": other_step(
            "printf '[build]\\nrustc-wrapper = \"x\"\\n' > rust/.cargo/config.toml"
        ),
        "another step writes a cargo config on Windows": other_step(
            "echo x > rust\\.cargo\\config"
        ),
        "workflow default shell": base.replace(
            "\njobs:\n", "\ndefaults:\n  run:\n    shell: cat {0}\njobs:\n", 1
        ),
        "job needs a skipped job": base.replace(
            "jobs:\n  ds-store:\n",
            "jobs:\n  gate:\n    if: false\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: echo hi\n  ds-store:\n    needs: gate\n",
            1,
        ),
        "job needs a job that does not exist": in_job("    needs: nowhere\n"),
        "matrix os from an input": sub(
            "${{ fromJSON(github.event_name == 'pull_request'",
            "${{ fromJSON(inputs.os) }} #",
        ),
        "matrix os from another expression": base.replace(
            '\'["ubuntu-latest","macos-latest","windows-latest"]\'', "inputs.os", 1
        ),
        "matrix os empty for a pull request": base.replace("'[\"ubuntu-latest\"]'", "'[]'", 1),
        "matrix os a complete expression of another shape": base.replace(
            "${{ fromJSON(github.event_name == 'pull_request' && '[\"ubuntu-latest\"]' || "
            '\'["ubuntu-latest","macos-latest","windows-latest"]\') }}',
            '${{ fromJSON(\'["ubuntu-latest","macos-latest","windows-latest"]\') }}',
            1,
        ),
        "checkout of another ref": sub(checkout, checkout + "        with:\n          ref: evil\n"),
        "checkout of another repository": sub(
            checkout, checkout + "        with:\n          repository: someone/else\n"
        ),
        "checkout into another path": sub(
            checkout, checkout + "        with:\n          path: elsewhere\n"
        ),
        "policy run by a python of the repository": sub(
            RUN_POLICY, "        run: ./evil/python -m core.gates.kernel_dependencies\n"
        ),
        "pull_request types": base.replace(
            "  pull_request:\n    branches: [main]\n",
            "  pull_request:\n    branches: [main]\n    types: [closed]\n",
            1,
        ),
        "push for tags only": base.replace(
            "  push:\n    branches: [main]\n", "  push:\n    tags: ['v*']\n", 1
        ),
        "push without .cargo": nb.replace('      - ".cargo/**"\n', "", 1),
        "pull_request without .cargo": cargo_head + cargo_tail,
        "paths cover the crates but not a cargo config in rust/": nb.replace(
            '      - "rust/**"\n',
            '      - "rust/ds-*/**"\n      - "rust/Cargo.toml"\n      - "rust/Cargo.lock"\n',
        ),
        "paths cover the crate sources but not their manifests": base.replace(
            '      - "rust/**"\n',
            '      - "rust/ds-*/src/**"\n      - "rust/Cargo.toml"\n      - "rust/Cargo.lock"\n'
            '      - "rust/.cargo/**"\n',
        ),
        "paths cover the crates and manifests but not their build scripts": base.replace(
            '      - "rust/**"\n',
            '      - "rust/ds-*/src/**"\n      - "rust/ds-*/Cargo.toml"\n      - "rust/Cargo.toml"\n'
            '      - "rust/Cargo.lock"\n      - "rust/.cargo/**"\n',
        ),
        "paths cover a cargo config of rust/ but not the one without an extension": nb.replace(
            '      - "rust/**"\n',
            '      - "rust/ds-*/**"\n      - "rust/Cargo.toml"\n      - "rust/Cargo.lock"\n'
            '      - "rust/.cargo/config.toml"\n',
        ),
        "paths cover the root cargo config but not the one without an extension": nb.replace(
            '      - ".cargo/**"\n', '      - ".cargo/config.toml"\n'
        ),
        "paths negate a manifest": base.replace(
            '      - "!rust/**/*.md"\n', '      - "!rust/**/*.md"\n      - "!rust/Cargo.toml"\n'
        ),
        "paths without rust-toolchain": base.replace('      - "rust-toolchain"\n', ""),
        "paths without rust-toolchain.toml": base.replace('      - "rust-toolchain.toml"\n', ""),
        "job continue-on-error": sub(job, job + "    continue-on-error: true\n"),
        "job continue-on-error expression": sub(job, job + "    continue-on-error: ${{ true }}\n"),
        "job if false": sub(job, job + "    if: false\n"),
        "job if on os": sub(job, job + "    if: matrix.os != 'ubuntu-latest'\n"),
        "job timeout 0": sub(job, "    timeout-minutes: 0\n"),
        "job runs-on unmatched": sub(
            "    runs-on: ${{ matrix.os }}\n", "    runs-on: [self-hosted, x]\n"
        ),
        "job shell default": sub(
            "    defaults:\n      run:\n        working-directory: rust\n",
            "    defaults:\n      run:\n        working-directory: rust\n        shell: cat {0}\n",
        ),
        "matrix exclude": base.replace(
            "      fail-fast: false\n      matrix:\n",
            "      fail-fast: false\n      matrix:\n        exclude:\n"
            "          - os: ubuntu-latest\n          - os: macos-latest\n"
            "          - os: windows-latest\n",
            1,
        ),
        "matrix without windows": base.replace(',"windows-latest"', "", 1),
        "policy --observed": sub(RUN_POLICY, f"        run: {POLICY_RUN} --observed\n"),
        "policy || true": sub(RUN_POLICY, f"        run: {POLICY_RUN} || true\n"),
        "policy echoed": sub(RUN_POLICY, f"        run: echo {POLICY_RUN}\n"),
        "policy in rust/": sub(
            "        working-directory: .\n" + RUN_POLICY,
            "        working-directory: rust\n" + RUN_POLICY,
        ),
        "fetch without --locked": sub(RUN_FETCH, "        run: cargo fetch\n"),
        "fetch after the build": sub(
            "      - name: Fetch the locked dependencies\n" + RUN_FETCH + "\n", ""
        ).replace(
            "      - name: Format\n",
            "      - name: Fetch\n" + RUN_FETCH + "\n      - name: Format\n",
            1,
        ),
        "fetch and build in one step, wrong order": sub(
            RUN_BUILD, "        run: |\n          " + BUILD + "\n          " + FETCH + "\n"
        ).replace("      - name: Fetch the locked dependencies\n" + RUN_FETCH + "\n", ""),
        "workflow env": base.replace(
            "env:\n  FORCE_", "env:\n  CARGO_NET_OFFLINE: 'false'\n  FORCE_", 1
        ),
        "no push trigger": re.sub(
            r"(?s)on:\n  push:.*?\n  pull_request:", "on:\n  pull_request:", base, count=1
        ),
        "pull_request for another branch": base.replace(
            "  pull_request:\n    branches: [main]\n", "  pull_request:\n    branches: [other]\n", 1
        ),
        "paths-ignore": base.replace(
            "  pull_request:\n    branches: [main]\n",
            "  pull_request:\n    branches: [main]\n    paths-ignore: ['**']\n",
            1,
        ),
    }
    for path in kd_workflow.WATCHED:
        if f'      - "{path}"\n' in base:  # rust/Cargo.lock is covered by rust/**
            m[f"paths without {path}"] = base.replace(f'      - "{path}"\n', "")
    m["paths without a kernel crate"] = base.replace('      - "rust/**"\n', "")
    return m


def test_a_commented_out_or_disabled_build_step_does_not_satisfy_the_check(workflow_text):
    assert kd.workflow_problems(workflow_text, KERNEL) == []
    survivors = []
    for label, text in _mutations(workflow_text).items():
        assert text != workflow_text, label
        problems = kd.workflow_problems(text, KERNEL)
        if len(problems) != 1 or "it does not: " not in problems[0]:
            survivors.append(label)
    assert survivors == []

    # Each says what is wrong, not only that something is.
    said = {
        "build commented out": "no step runs `cargo build",
        "build || true": "chained, piped, backgrounded or redirected",
        "exit 0 before the build": "after `exit`",
        "build in if false": "inside a block",
        "build in a heredoc": "here-document",
        "build --help": "`--help`",
        "build --manifest-path": "`--manifest-path`",
        "build without one crate": "lacks `-p ds-native`",
        "build without --offline": "lacks `--offline`",
        "build step if false": "has `if: False`",
        "build step continue-on-error true": "continue-on-error",
        "build step custom shell": "shell: cat {0}",
        "job timeout 0": "timeout-minutes: 0",
        "job runs-on unmatched": "`runs-on`",
        "matrix exclude": "exclude",
        "matrix without windows": "windows-latest",
        "policy --observed": "--observed",
        "policy in rust/": "not `.`",
        "fetch after the build": "after the kernel build",
        "no push trigger": "`push`",
        "paths without core/gates/kernel_workflow.py": "kernel_workflow.py",
        "exit after a semicolon before the build": "after `exit`",
        "export before the build": "not the only one",
        "export after a comment ending in a backslash": "not the only one",
        "cd after a comment ending in a backslash": "not the only one",
        "function cargo after a comment ending in a backslash": "2 command lines",
        "alias after a comment ending in a backslash": "not the only one",
        "a command after a trailing comment ending in a backslash": "not the only one",
        "a # inside a word is not a comment": "lacks `--offline`",
        "function cargo before the build": "2 command lines",
        "fetch and build in one step": "not the only one",
        "job container": "`container`",
        "job services": "`services`",
        "trap before the build": "after `trap`",
        "set +e in an if before the build": "after `set +e`",
        "build step env PATH": "sets `PATH`",
        "job env LD_PRELOAD": "the job sets `LD_PRELOAD`",
        "workflow env BASH_ENV": "the workflow sets `BASH_ENV`",
        "another step writes GITHUB_ENV": "GITHUB_ENV",
        "another step writes a cargo config": "cargo config",
        "workflow default shell": "the workflow sets `shell: cat {0}`",
        "job needs a skipped job": "needs 'gate'",
        "matrix os from an input": "literal list",
        "checkout of another ref": "`ref`",
        "policy run by a python of the repository": "is not `python -m core.gates",
        "pull_request types": "`types`",
        "push for tags only": "`tags`",
        "push without .cargo": "does not cover `.cargo/config.toml`",
        "paths cover the crates but not a cargo config in rust/": "`rust/.cargo/config.toml`",
        "paths cover the crate sources but not their manifests": "`rust/ds-native/Cargo.toml`",
        "paths cover the crates and manifests but not their build scripts": "`rust/ds-native/build.rs`",
        "paths cover a cargo config of rust/ but not the one without an extension": "`rust/.cargo/config`",
        "paths cover the root cargo config but not the one without an extension": "`.cargo/config`",
        "build step env as an expression": "not a table of variables",
        "paths without rust-toolchain": "`rust-toolchain`",
    }
    mutations = _mutations(workflow_text)
    for label, why in said.items():
        (message,) = kd.workflow_problems(mutations[label], KERNEL)
        assert why in message.split("it does not: ", 1)[1], (label, why, message)

    # What counts still counts: a comment before the command, a continued line, `python3`, and the
    # pull_request matrix that is only Linux (a push runs all three).
    ok = [
        workflow_text.replace(
            RUN_BUILD, f"        run: |\n          # {BUILD}\n          {BUILD}\n"
        ),
        # A comment, with or without a backslash at its end, around the one command is no command.
        workflow_text.replace(
            RUN_BUILD, f"        run: |\n          # note \\\n          {BUILD} # note \\\n"
        ),
        workflow_text.replace(
            RUN_BUILD,
            "        run: |\n          "
            + BUILD.replace(" -p ds-events", " \\\n            -p ds-events", 1)
            + "\n",
        ),
        workflow_text.replace(
            RUN_POLICY, "        run: python3 -m core.gates.kernel_dependencies\n"
        ),
    ]
    for text in ok:
        assert kd.workflow_problems(text, KERNEL) == []
    # PyYAML keeps the last of two keys, so a second `run:` would replace the one that was checked.
    (message,) = kd.workflow_problems(
        workflow_text.replace(RUN_BUILD, RUN_BUILD + "        run: echo hi\n"), KERNEL
    )
    assert "not valid YAML" in message and "'run' appears twice" in message, message
    assert kd.workflow_problems(workflow_text, KERNEL, ["aarch64-apple-darwin"]) == []
    (message,) = kd.workflow_problems(workflow_text, KERNEL, ["riscv64-unknown-none"])
    assert "no runner is known" in message


def test_the_script_reader_agrees_with_its_docstring():
    lines = kd_workflow.script_lines(
        "echo a\nif true; then\n  x\nfi\ny && z\ncat <<EOF\nw\nEOF\nexit 1\nafter\n"
    )
    verdict = {" ".join(line.tokens): line.simple for line in lines}
    assert verdict == {
        "echo a": True,
        "if true ; then": False,
        "x": False,
        "fi": False,
        "y && z": False,
        "cat << EOF": False,
        "w": False,
        "exit 1": True,
        "after": False,
    }
    # A comment ends at its line, a backslash in it continues nothing, and what is not a comment
    # (`$#`, `a#b`, a quoted or escaped `#`, a here-document's text) is left alone.
    strip = kd_workflow._strip_comments
    assert strip("# a \\\nexport X=1\nb # c \\\nd") == "\nexport X=1\nb \nd"
    assert (
        strip("echo $# a#b 'x # y' \"p # q\" \\# z ;# w") == "echo $# a#b 'x # y' \"p # q\" \\# z ;"
    )
    assert (
        strip("cat <<'EOF'\ndon't # keep\nEOF\n# gone\nx") == "cat <<'EOF'\ndon't # keep\nEOF\n\nx"
    )
    assert strip("a <<-X <<Y\n# x\nX\n# y\nY\nz # c") == "a <<-X <<Y\n# x\nX\n# y\nY\nz "
    assert strip("cat <<-X\n# x\nX\n# y") == "cat <<-X\n# x\nX\n"
    assert strip("cat <<<x\n# y\nz") == "cat <<<x\n\nz"  # a here-string has no body
    assert strip("echo 'a \\\n# b' # c") == "echo 'a \\\n# b' "
    assert strip('echo "a \\" # b" # c') == 'echo "a \\" # b" '
    after = kd_workflow.script_lines("cat <<EOF\ndon't\nEOF\n# note \\\nexport X=1\n")
    assert [line.tokens for line in after][-1] == ["export", "X=1"]
    assert kd_workflow.script_lines("echo a#b; export X=1")[0].tokens[:2] == ["echo", "a#b"]
    assert "inside a block" in next(ln.why for ln in lines if ln.tokens == ["x"])
    assert "after `exit`" in next(ln.why for ln in lines if ln.tokens == ["after"])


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
    shutil.copy2(REPO / "rust" / crate / "Cargo.toml", rust / crate / "Cargo.toml")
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
            "use std::os::unix::net::UnixStream;",
            "fn f() { libc::socket(1, 2, 3); }",
            "use windows_sys::Win32::Networking::WinSock::socket;",
        ],
        "fs": [
            "use std::fs;",
            "use std::fs::{self, File};",
            "fn f() { std::fs::read(p); }",
            "use std::*;\nfn f() { fs::read(p); }",
            "use std as s;\nfn f() { s::fs::read(p); }",
            "extern crate std as s;\nfn f() { s::fs::read(p); }",
            "fn f() { std::os::unix::fs::symlink(a, b); }",
            "use std::os::windows::fs::symlink_file;",
            "fn f() { libc::open(p, 0); }",
            "fn f() { libc::dup2(1, 2); }",
            "fn f() { libc::pipe(a); }",
            "fn f() { libc::mmap(a, 1, 2, 3, 4, 5); }",
            "fn f() { libc::read(1, a, 1); }",
            "fn f() { libc::write(1, a, 1); }",
            "fn f() { libc::freopen(a, b, c); }",
            "fn f() { libc::getdents64(1, a, 1); }",
            "use libc::{open, pid_t};",
            "use windows_sys::Win32::Storage::FileSystem::CreateFileW;",
        ],
        "process": [
            "use std::process::Command;",
            "use std::{process};",
            "fn f() { std::process::exit(1); }",
            "use std::os::unix::process::CommandExt;",
            "fn f() { libc::fork(); }",
            "fn f() { libc::dlopen(a, 1); }",
            "fn f() { libc::dlsym(a, b); }",
            "fn f() { libc::unshare(1); }",
            "use windows_sys::Win32::System::Threading::OpenProcess;",
            "use windows_sys::Win32::System::{JobObjects::TerminateJobObject, Threading::X};",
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
    # The same effects under another name: a renamed crate or module, a module imported on its way
    # to the item, a glob, a raw identifier. None of them hides what it does.
    spelled = {
        "fs": [
            "use libc as l;\nfn f() { l::open(p, 0); }",
            "extern crate libc as l;\nfn f() { l::open(p, 0); }",
            "use libc::{self as l};\nfn f() { l::open(p, 0); }",
            "use windows_sys as w;\nfn f() { w::Win32::Storage::FileSystem::CreateFileW(); }",
            "use windows_sys::Win32::Storage as st;\nfn f() { st::FileSystem::CreateFileW(); }",
            "use std::{self as s};\nfn f() { s::fs::read(p); }",
            "use std::os::unix;\nfn f() { unix::fs::symlink(a, b); }",
            "use std::os;\nfn f() { os::unix::fs::symlink(a, b); }",
            "use std::os::unix as u;\nfn f() { u::fs::symlink(a, b); }",
            "use std::os::*;\nfn f() { unix::fs::symlink(a, b); }",
            "use std::os::unix::*;\nfn f() { fs::symlink(a, b); }",
            "use std::r#fs;",
            "fn f() { std::r#fs::read(p); }",
            "fn f() { r#std::fs::read(p); }",
            "use std::os as o;\nuse o::unix as u;\nfn f() { u::fs::symlink(a, b); }",
        ],
        "net": [
            "use libc as l;\nfn f() { l::socket(1, 2, 3); }",
            "use std as s;\nuse s::net as n;\nfn f() { n::TcpStream::connect(a); }",
            "use std::*;\nfn f() { net::TcpStream::connect(a); }",
        ],
        "process": [
            "use libc as l;\nfn f() { l::fork(); }",
            "use libc::{self as l};\nfn f() { l::kill(1, 2); }",
            "use windows_sys as w;\nfn f() { w::Win32::System::Threading::OpenProcess(); }",
            "use std::os::unix::*;\nfn f() { process::CommandExt::exec(c); }",
        ],
    }
    for cap, lines in spelled.items():
        for line in lines:
            n += 1
            got = problems("ds-store", {"src/fresh.rs": line + "\n"}, name=f"s{n}")
            assert len(got) == 1 and "src/fresh.rs" in got[0] and f"uses {cap}" in got[0], (
                line,
                got,
            )
    # libc::syscall is whatever its number says, so it is all three.
    n += 1
    got = problems("ds-store", {"src/fresh.rs": "fn f() { libc::syscall(1); }\n"}, name=f"s{n}")
    assert sorted(p.split(" uses ")[1].split(",")[0] for p in got) == ["fs", "net", "process"], got

    # The ways to reach the system that the scan cannot read are refused, not guessed at.
    for n, (line, why) in enumerate(
        [
            ('extern "C" {\n    fn getpid() -> i32;\n}', "`extern` block"),
            ('unsafe extern "C" {\n    pub fn getpid() -> i32;\n}', "`extern` block"),
            ("extern {\n    fn getpid() -> i32;\n}", "`extern` block"),
            ('#[link(name = "c")]\nextern "C" { fn getpid() -> i32; }', "`extern` block"),
            ('fn f() { unsafe { core::arch::asm!("syscall"); } }', "inline assembly"),
            ('use std::arch::asm;\nfn f() { unsafe { asm!("nop"); } }', "inline assembly"),
            ("use core::arch::asm as a;\n", "inline assembly"),
            ('core::arch::global_asm!(".text");', "inline assembly"),
            ('fn f() { unsafe { asm!("nop"); } }', "inline assembly"),
            ('global_asm!(".text");', "inline assembly"),
            ("use libc as l;\nuse l::*;", "imports libc with a glob"),
            ("fn f() { libc::frobnicate(); }", "libc::frobnicate, which is neither"),
            ("use libc::sendmmsg;", "libc::sendmmsg, which is neither"),
            ("use windows_sys::Win32::System::Threading::*;", "imports windows_sys with a glob"),
            (
                "use windows_sys::Win32::System::Memory::VirtualAlloc;",
                "windows_sys::Win32::System::Memory::VirtualAlloc",
            ),
            ("use windows_sys::Win32::System::Diagnostics::Debug::X;", "Diagnostics::Debug::X"),
            ("use windows_sys::Win32::Security::X;", "windows_sys::Win32::Security::X"),
            ("use windows_sys::core::PCWSTR;", "windows_sys::core::PCWSTR"),
            ("use windows_sys as w;\nfn f() { w::Win32::System::Memory::X; }", "System::Memory::X"),
            (
                "use windows_sys::Win32::System as sys;\nfn f() { sys::Memory::X; }",
                "System::Memory::X",
            ),
        ]
    ):
        got = problems("ds-store", {"src/fresh.rs": line + "\n"}, name=f"ffi{n}")
        assert any("src/fresh.rs" in p and why in p for p in got), (line, got)
    # Inside what the policy reads, and a path that only leads there, windows_sys is fine.
    got = problems(
        "ds-store",
        {"src/fresh.rs": "use windows_sys::Win32;\nuse windows_sys::Win32::Foundation::HANDLE;\n"},
        name="ws-ok",
    )
    assert got == [], got
    # An effect reached through a function another module re-exports is not seen: the policy says
    # so under not_covered (a kernel file calling `crate::glue::fork()`).
    got = problems("ds-store", {"src/fresh.rs": "fn f() { crate::glue::fork(); }\n"}, name="glue")
    assert got == [], got

    # An alias chain is followed to its end, however long, and a cycle ends it.
    chain = "".join(f"use a{i} as a{i + 1};\n" for i in range(1, 9))
    got = problems(
        "ds-store",
        {"src/fresh.rs": chain + "use libc as a1;\nfn f() { a9::kill(1, 2); }\n"},
        name="chain",
    )
    assert len(got) == 1 and "uses process" in got[0], got
    assert (
        problems(
            "ds-store",
            {"src/fresh.rs": "use a as b;\nuse b as a;\nfn f() { a::x(); }\n"},
            name="cycle",
        )
        == []
    )
    assert (
        problems("ds-store", {"src/fresh.rs": "use x::y as x;\nfn f() { x::z(); }\n"}, name="self")
        == []
    )
    # A crate declared with `extern crate` is reachable by way of the module that has it.
    for n, line in enumerate(
        [
            "mod ffi { pub extern crate libc; }\nfn f() { ffi::libc::kill(1, 2); }",
            "extern crate libc;\nfn f() { crate::libc::kill(1, 2); }",
            "mod ffi { pub extern crate libc as l; }\nfn f() { ffi::l::kill(1, 2); }",
        ]
    ):
        got = problems("ds-store", {"src/fresh.rs": line + "\n"}, name=f"ext{n}")
        assert len(got) == 1 and "uses process" in got[0], (line, got)

    # A name a `use` introduces is followed after `crate::`, `self::` and a module path, and a
    # second rename ends in the same place.
    for n, (line, cap) in enumerate(
        [
            ("use libc as l;\nfn f() { crate::l::kill(1, 2); }", "process"),
            ("use libc as l;\nfn f() { self::l::kill(1, 2); }", "process"),
            ("mod ffi { pub use libc as l; }\nfn f() { ffi::l::kill(1, 2); }", "process"),
            ("mod ffi { pub use libc as l; }\nfn f() { crate::ffi::l::kill(1, 2); }", "process"),
            ("use libc as l;\nuse l as m;\nfn f() { crate::m::kill(1, 2); }", "process"),
            ("use std as s;\nfn f() { crate::s::fs::read(p); }", "fs"),
            ("mod m { pub use std as s; }\nfn f() { m::s::process::Command::new(c); }", "process"),
            (
                "use windows_sys as w;\nfn f() { crate::w::Win32::System::Threading::X(1); }",
                "process",
            ),
            ("use std::os as o;\nfn f() { crate::o::unix::fs::symlink(a, b); }", "fs"),
        ]
    ):
        got = problems("ds-store", {"src/fresh.rs": line + "\n"}, name=f"s4-{n}")
        assert len(got) == 1 and f"uses {cap}" in got[0], (line, got)
    got = problems(
        "ds-store",
        {
            "src/fresh.rs": "use windows_sys as w;\nfn f() { crate::w::Win32::System::Memory::X(1); }\n"
        },
        name="s4-w",
    )
    assert any("System::Memory::X" in p for p in got), got
    # Declared: a path in a file that does not have the import is not seen, and a name that goes
    # round in a circle ends.
    for n, line in enumerate(
        [
            "fn f() { crate::l::kill(1, 2); }",
            "use m::b as b;\nfn f() { x::b::c(); }",
            "use a::b as b;\nuse b::a as a;\nfn f() { crate::a::b::a::b::c(); }",
        ]
    ):
        assert problems("ds-store", {"src/fresh.rs": line + "\n"}, name=f"s4-no{n}") == [], line

    # A module file is out of the scan only when every declaration of it is test-only.
    evil = "fn f() { std::fs::read(p); }\n"
    for n, (decls, extra) in enumerate(
        [
            ("#[cfg(test)] mod evil;\n#[cfg(not(test))] mod evil;\n", {}),
            ("#[cfg(not(test))] mod evil;\n#[cfg(test)] mod evil;\n", {}),
            ("#[cfg(test)] mod evil;\nmod evil;\n", {}),
            ("mod evil;\n#[cfg(test)] mod evil;\n", {}),
            ("#[cfg(test)] mod evil;\n#[cfg(unix)] mod evil;\n", {}),
            ("mod a;\n", {"src/fresh/a.rs": "#[cfg(test)] mod b;\nmod b;\n"}),
        ]
    ):
        files = {"src/fresh.rs": decls, "src/fresh/evil.rs": evil, **extra}
        if extra:
            files["src/fresh/a/b.rs"] = evil
            del files["src/fresh/evil.rs"]
        got = problems("ds-store", files, name=f"mod{n}")
        assert len(got) == 1 and "uses fs" in got[0] and "src/fresh/" in got[0], (decls, got)
    # ...whether the module is `evil.rs` or `evil/mod.rs`.
    got = problems(
        "ds-store",
        {"src/fresh.rs": "#[cfg(test)] mod evil;\nmod evil;\n", "src/fresh/evil/mod.rs": evil},
        name="mod-rs",
    )
    assert len(got) == 1 and "src/fresh/evil/mod.rs" in got[0], got
    got = problems(
        "ds-store",
        {"src/fresh.rs": "#[cfg(test)] mod evil;\n", "src/fresh/evil/mod.rs": evil},
        name="mod-rs-ok",
    )
    assert got == [], got
    for n, decls in enumerate(["#[cfg(test)] mod evil;\n", "#[cfg(all(test, unix))] mod evil;\n"]):
        got = problems(
            "ds-store", {"src/fresh.rs": decls, "src/fresh/evil.rs": evil}, name=f"modok{n}"
        )
        assert got == [], (decls, got)

    # What is not a use: an attribute on a field, variant, argument, arm, statement or expression
    # marks only that one, so the code after it is scanned. Each line has a use of std::fs after
    # the attributed thing (kept), or inside it (dropped).
    probe = "std::fs::read(p);"
    kept = [
        f"struct S {{ #[cfg(test)] a: u8, b: u8 }} fn f() {{ {probe} }}",
        f"struct S {{ b: u8, #[cfg(test)] a: u8 }} fn f() {{ {probe} }}",
        f"struct S {{ #[cfg(test)] a: HashMap<K, V>, b: u8 }} fn f() {{ {probe} }}",
        f"union U {{ #[cfg(test)] a: u8, b: u8 }} fn f() {{ {probe} }}",
        f"enum E {{ #[cfg(test)] A, B }} fn f() {{ {probe} }}",
        f"enum E {{ #[cfg(test)] A {{ x: u8 }}, B }} fn f() {{ {probe} }}",
        f"enum E {{ #[cfg(test)] A(u8, u8), B }} fn f() {{ {probe} }}",
        f"struct S(#[cfg(test)] u8, u8); fn f() {{ {probe} }}",
        "struct S(#[cfg(test)] u8, std::fs::File);",
        "fn g(#[cfg(test)] a: u8, b: std::fs::File) {}",
        "fn g(#[cfg(test)] a: u8, b: u8) { std::fs::read(p); }",
        "enum E<F: for<'a> Fn(&'a u8)> { #[cfg(test)] A, B(std::fs::File) }",
        "struct S { #[cfg(test)] a: u8, b: std::fs::File }",
        f"fn g() {{ match x {{ #[cfg(test)] A => {{ 1 }} B => {{ {probe} }} }} }}",
        f"fn g() {{ match x {{ #[cfg(test)] A => 1, B => {{ {probe} }} }} }}",
        f"fn g() {{ #[cfg(test)] let a = S {{ x: 1, y: {{ 2 }} }}; {probe} }}",
        f"fn g() {{ #[cfg(test)] h(); {probe} }}",
        f"fn g() {{ {probe} #[cfg(test)] h() }} fn f() {{ {probe} }}",
        f"#[cfg(test)] use x::{{a, b}}; fn f() {{ {probe} }}",
        f"#[cfg(test)] mod m; fn f() {{ {probe} }}",
        f"#[cfg(test)] impl X {{ fn t() {{}} }} fn f() {{ {probe} }}",
        f"#[cfg(test)] const X: S = S {{ a: {{ 1 }}, b: [1; 2] }}; fn f() {{ {probe} }}",
        f"#[cfg(all(test, unix))] fn t() {{}} fn f() {{ {probe} }}",
        f"#[cfg(test)] #[derive(A, B)] struct T {{ x: u8 }} fn f() {{ {probe} }}",
        f"mod m {{ #![cfg(test)] }} fn f() {{ {probe} }}",
        f"#[cfg(not(test))] fn t() {{ {probe} }}",
        f"#[cfg(any(test, unix))] fn t() {{ {probe} }}",
        f'#[cfg(feature = "x")] fn t() {{ {probe} }}',
        f"#[cfg(not(all(test, unix)))] fn t() {{ {probe} }}",
        # `else` is a word: `elsewhere(..)` is the next statement, not a continuation.
        f"fn f() {{ #[cfg(test)] {{ a(); }} elsewhere({probe[:-1]}); }}",
        f"fn f() {{ #[cfg(test)] {{ a(); }} else_flag({probe[:-1]}); }}",
        # A struct literal in a condition or an argument is a comma list, whatever the keyword.
        f"fn f() {{ if g(S {{ #[cfg(test)] a: 1, b: {probe[:-1]}, ..D }}) {{}} }}",
        f"fn f() {{ while g(S {{ #[cfg(test)] a: 1, b: {probe[:-1]}, ..D }}) {{}} }}",
        f"fn f() {{ for x in g(S {{ #[cfg(test)] a: 1, b: {probe[:-1]}, ..D }}) {{}} }}",
        f"fn f() {{ if let Some(x) = g(S {{ #[cfg(test)] a: 1, b: {probe[:-1]}, ..D }}) {{}} }}",
        f"fn f() {{ h([S {{ #[cfg(test)] a: 1, b: {probe[:-1]} }}]); }}",
        f"fn f() {{ match y {{ A if g => S {{ #[cfg(test)] a: 1, b: {probe[:-1]} }}, _ => 2 }} }}",
        f"fn f() {{ let s = S {{ #[cfg(test)] a: 1, b: {probe[:-1]} }}; }}",
        f"fn f() {{ return S {{ #[cfg(test)] a: 1, b: {probe[:-1]} }}; }}",
        f"static X: S = S {{ #[cfg(test)] a: 1, b: {probe[:-1]} }};",
        # `<<`, `<=`, `<-` and a number before `<` are operators, not generic arguments.
        f"fn f() {{ S {{ #[cfg(test)] a: 1<<2, b: {probe[:-1]} }}; }}",
        f"fn f() {{ S {{ #[cfg(test)] a: n<=2, b: {probe[:-1]} }}; }}",
        f"fn f() {{ S {{ #[cfg(test)] a: n< 2, b: {probe[:-1]} }}; }}",
        f"fn f() {{ S {{ #[cfg(test)] a: n<-1, b: {probe[:-1]} }}; }}",
        f"fn f() {{ S {{ #[cfg(test)] a: 1<2, b: {probe[:-1]} }}; }}",
        f"fn f() {{ S {{ #[cfg(test)] a: n<<2, b: {probe[:-1]} }}; }}",
    ]
    dropped = [
        f"mod m {{ #[cfg(test)] fn t<A>(a: A) where A: X, A: Y {{ {probe} }} }}",
        f"#[allow(unused)] mod m {{ #[cfg(test)] fn t<A>(a: A) where A: X, A: Y {{ {probe} }} }}",
        f"pub(crate) mod m {{ #[cfg(test)] fn t<A>(a: A) where A: X, A: Y {{ {probe} }} }}",
        f"unsafe impl X for Y {{ #[cfg(test)] fn t<A>(a: A) where A: X, A: Y {{ {probe} }} }}",
        f"#[derive(A)] impl<T> X for Y<T> {{ #[cfg(test)] fn t<A>() where A: X, A: Y {{ {probe} }} }}",
        f"trait T {{ #[cfg(test)] fn t<A>() where A: X, A: Y {{ {probe} }} }}",
        f"fn f() {{ unsafe {{ #[cfg(test)] {{ {probe} }} h(a, b); }} }}",
        f"fn f() {{ 'a: loop {{ #[cfg(test)] fn t<A>() where A: X, A: Y {{ {probe} }} }} }}",
        f"fn f() {{ {{ #[cfg(test)] fn t<A>() where A: X, A: Y {{ {probe} }} }} }}",
        f"fn f() {{ unsafe {{ #[cfg(test)] fn t<A>() where A: X, A: Y {{ {probe} }} }} }}",
        f'extern "C" {{ #[cfg(test)] fn t<A>() where A: X, A: Y {{ {probe} }} }}',
        f"fn f() {{ #[cfg(test)] fn t<A>() where A: X, A: Y {{ {probe} }} }}",
        f"fn f() {{ #[cfg(test)] {{ {probe} }} elsewhere(); }}",
        f"fn f() {{ #[cfg(test)] {{ {probe} }} else_flag(); }}",
        f"fn f() {{ #[cfg(test)] if a {{ {probe} }} else if b {{ {probe} }} else {{ {probe} }} }}",
        f"#[cfg(test)] fn t() {{ {probe} }}",
        f"#[cfg(test)] fn t<A, B>(a: A) -> HashMap<K, V> where A: X, B: Y {{ {probe} }}",
        f"#[cfg(test)] mod m {{ fn t() {{ {probe} }} }}",
        f"#[cfg(test)] impl<T> X for Y<T> where T: A, T: B {{ fn t() {{ {probe} }} }}",
        f"#[cfg(test)] const X: u8 = {{ {probe} 1 }};",
        f"#[cfg(all(test, unix))] fn t() {{ {probe} }}",
        f'#[cfg(all(test, feature = "x"))] fn t() {{ {probe} }}',
        f"#[cfg(not(not(test)))] fn t() {{ {probe} }}",
        f"#[cfg(not(any(not(test), unix)))] fn t() {{ {probe} }}",
        "struct S { #[cfg(test)] a: HashMap<K, std::fs::File>, b: u8 }",
        "#[cfg(test)] use std::fs;",
        f"fn g() {{ #[cfg(test)] {probe} }}",
        f"fn g() {{ #[cfg(test)] if a {{ {probe} }} else {{ {probe} }} h(); }}",
        f"fn g() {{ match x {{ #[cfg(test)] A => {{ {probe} }} B => 1, }} }}",
        "fn g() { match x { #[cfg(test)] A => std::fs::read(p), B => 1, } }",
        f"mod m {{ #![cfg(test)] fn t() {{ {probe} }} }}",
        f"#![cfg(test)]\nfn t() {{ {probe} }}",
    ]
    for line in kept:
        code, _ = scan.drop_test_code(scan.strip_literals(line))
        assert "fs" in scan.capabilities_used(code), line
    for line in dropped:
        code, _ = scan.drop_test_code(scan.strip_literals(line))
        assert "fs" not in scan.capabilities_used(code), line
    assert scan.drop_test_code("#[cfg(test)] mod m; mod n { }")[1] == {"m"}
    assert scan.drop_test_code("#[cfg(test)] mod m { } mod n;")[1] == set()
    # ...and through the real path, a field's attribute no longer hides the next function.
    got = problems(
        "ds-store",
        {"src/fresh.rs": "struct S { #[cfg(test)] a: u8, b: u8 }\nfn f() { std::fs::read(p); }\n"},
        name="field",
    )
    assert len(got) == 1 and "uses fs" in got[0], got

    # What names a type or a constant, not a call, is not an effect; a glob cannot be read.
    got = problems(
        "ds-store",
        {
            "src/fresh.rs": "fn f() -> libc::pid_t { libc::ESRCH }\nuse libc::EINTR;\n"
            "fn g(a: libc::c_int, r: libc::rlimit) -> libc::pid_t { libc::getpid() }\n"
        },
        name="types",
    )
    assert got == []
    for crate_ in ("libc", "windows_sys"):
        got = problems("ds-store", {"src/fresh.rs": f"use {crate_}::*;\n"}, name=f"glob-{crate_}")
        assert len(got) == 1 and f"imports {crate_} with a glob" in got[0], got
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

    # Every key the policy has is explained by the section that says what is enforced.
    for key in set(policy) - {"version", "crates"}:
        assert f"`{key}`" in enforced, key
    for key in ("capabilities", "workspace_closure", "kernel_modules"):
        assert any(key in e for e in policy["crates"].values())
    assert "`capabilities`" in enforced and "`workspace_closure`" in enforced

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


def test_the_guards_of_the_check_run_on_every_push():
    """The rust-local gate runs the check, not these tests: unless something runs them, a guard can
    rot and the document can drift from the policy with every gate green."""
    manifest = yaml.safe_load(
        (REPO / "canonical/policies/pre-push.yaml").read_text(encoding="utf-8")
    )
    gates = {g["id"]: g for g in manifest["gates"]}
    command = " ".join(str(word) for word in gates["pin-tests"]["command"])
    assert "tests/unit/test_kernel_dependency_policy.py" in command
