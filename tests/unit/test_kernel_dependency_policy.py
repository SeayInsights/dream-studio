"""A dependency change to a kernel crate fails CI unless the policy declares it.

The kernel source is read by ``rust/ds-kernel-scan`` (``syn``), and these tests build that program
once (``scanner``, from a copy of ``rust/``) and run it: every planted source of
``rust/ds-kernel-scan/tests/planted.txt`` is a crate on disk with a verdict, and the gate-level
tests damage a copy of the real kernel crates and expect the gate's own sentences. The workflow
is read as parsed YAML and pinned text, so its tests damage the real workflow one key or one line
at a time.

The cargo-backed tests recompute each kernel crate's closure from ``cargo tree --locked`` (a few
seconds once the sources are fetched, so they need cargo and, on a cold cache, the network). The
rest exercise the comparison, the source reading and the workflow check on data, so they run anywhere
cargo does.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from core.gates import kernel_dependencies as kd
from core.gates import kernel_workflow as kd_workflow

REPO = Path(__file__).resolve().parents[2]
KERNEL = ["ds-authority", "ds-checks", "ds-events", "ds-native", "ds-spool", "ds-store"]
needs_cargo = pytest.mark.skipif(
    kd.find_cargo() is None,
    reason="cargo is not installed; the Rust workflow and the pre-push gate run this check for real",
)
PLANTED = REPO / "rust" / "ds-kernel-scan" / "tests" / "planted.txt"


@pytest.fixture(scope="module")
def policy() -> dict:
    return kd.load_policy(REPO)


def _observed_from(policy: dict) -> dict:
    """What cargo would report if the policy were exactly true."""
    observed = {}
    for crate, e in policy["crates"].items():
        pins, bad = kd.parse_pins(e)
        other, bad_other = kd.parse_pins(e, "other_targets")
        assert not bad and not bad_other
        everywhere: dict[str, set[str]] = {n: set(v) for n, v in pins.items()}
        for name, versions in other.items():
            everywhere.setdefault(name, set()).update(versions)
        observed[crate] = {
            "third_party": set(pins),
            "versions": {n: set(v) for n, v in pins.items()},
            "sources": {},
            "direct_third_party": set(e["direct"]),
            "direct_workspace": set(e["workspace"]),
            "workspace_closure": set(e["workspace_closure"]),
            "every_target": {
                "third_party": set(everywhere),
                "versions": everywhere,
                "sources": {},
                "direct_third_party": set(e["direct"]),
                "direct_workspace": set(e["workspace"]),
                "workspace_closure": set(e["workspace_closure"]),
            },
        }
    return observed


def _closures_from(policy: dict) -> dict:
    """``_observed_from`` and a closure for each ``shipped`` crate: every local crate the policy
    scans or names, as cargo would report them if the policy were exactly true."""
    observed = _observed_from(policy)
    local = {c for c, e in policy["crates"].items() if e["role"] != "tool"}
    local |= set(policy.get("unscanned") or {})
    for root in policy.get("shipped") or []:
        reach = local - {root}
        closure = {
            "third_party": set(),
            "versions": {},
            "sources": {},
            "direct_third_party": set(),
            "direct_workspace": set(),
            "workspace_closure": set(reach),
        }
        observed[root] = {**closure, "every_target": copy.deepcopy(closure)}
    return observed


def _add(observed: dict, crate: str, name: str, version: str = "1.0.0", direct: bool = False):
    """A crate the closure now holds that the policy does not list."""
    seen = observed[crate]
    for closure in (seen, seen["every_target"]):
        closure["third_party"].add(name)
        closure["versions"].setdefault(name, set()).add(version)
        if direct:
            closure["direct_third_party"].add(name)


_EMPTY_WORKSPACE = '[workspace]\nmembers = []\nresolver = "2"\n'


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
    shutil.copytree(
        REPO / kd_workflow.WORKFLOWS_DIR, dest / kd_workflow.WORKFLOWS_DIR, dirs_exist_ok=True
    )
    if patches:
        policy_file = dest / kd.POLICY
        text = policy_file.read_text(encoding="utf-8")
        assert "\npatches: []\n" in text
        policy_file.write_text(
            text.replace("\npatches: []\n", f"\npatches: [{', '.join(patches)}]\n"),
            encoding="utf-8",
        )
    return dest


# --- the planted sources: the specification of the source reading ---------------------------------
#
# ``planted.txt`` is read by the Rust test ``planted_cases`` (through the library) and here (through
# the program the gate runs); the format is described at its top. A case the reading gets wrong
# fails in both.

_DEFAULT_EXTERNS = "sha2 libc windows_sys serde_json thiserror evil"


def parse_planted(text: str) -> list[dict]:
    cases: list[dict] = []
    block: tuple[str, str] | None = None
    for line in text.splitlines():
        if line == "#" or line.startswith("# "):
            continue
        if line.startswith("## "):
            cases.append(
                {
                    "name": line[3:].strip(),
                    "externs": None,
                    "roots": [],
                    "build": [],
                    "files": {},
                    "expect": {},
                }
            )
            block = None
            continue
        if not cases:
            continue
        case = cases[-1]
        if line.startswith("### expect"):
            path = line[len("### expect") :].strip() or "src/lib.rs"
            case["expect"].setdefault(
                path, {"caps": set(), "crates": None, "refuse": [], "excluded": False}
            )
            block = ("expect", path)
        elif line.startswith("### "):
            case["files"][line[4:].strip()] = ""
            block = ("source", line[4:].strip())
        elif block is None:
            if line.startswith("externs:"):
                case["externs"] = line[len("externs:") :].strip()
            if line.startswith("roots:"):
                case["roots"] = line[len("roots:") :].split()
            if line.startswith("build:"):
                case["build"] = line[len("build:") :].split()
        elif block[0] == "source":
            case["files"][block[1]] += line + "\n"
        elif line.strip():
            want = case["expect"][block[1]]
            key, _, value = line.partition(":")
            value = value.strip()
            key = key.strip()
            if key == "caps":
                want["caps"] = set(value.split())
            elif key == "crates":
                want["crates"] = set(value.split())
            elif key == "refuse":
                want["refuse"].append(value)
            elif key == "excluded":
                want["excluded"] = value == "yes"
            else:
                raise AssertionError(f"{case['name']}: unknown expectation {key!r}")
    return cases


def _externs_of(spec: str | None) -> dict[str, str]:
    out = {}
    for entry in (spec if spec is not None else _DEFAULT_EXTERNS).split():
        name, _, real = entry.partition("=")
        out[name] = real or name
    return out


def _wrong(path: str, want: dict, got: dict) -> list[str]:
    wrong = []
    if set(got["capabilities"]) != want["caps"]:
        wrong.append(
            f"{path}: capabilities {sorted(got['capabilities'])}, wanted {sorted(want['caps'])}"
        )
    if want["crates"] is not None and set(got["crates"]) != want["crates"]:
        wrong.append(f"{path}: crates {sorted(got['crates'])}, wanted {sorted(want['crates'])}")
    if got["excluded"] != want["excluded"]:
        wrong.append(f"{path}: excluded {got['excluded']}, wanted {want['excluded']}")
    unmatched = list(got["refusals"])
    for text in want["refuse"]:
        hit = next((r for r in unmatched if text in r), None)
        if hit is None:
            wrong.append(f"{path}: no refusal contains `{text}`; refusals: {got['refusals']}")
        else:
            unmatched.remove(hit)
    wrong += [f"{path}: unexpected refusal: {extra}" for extra in unmatched]
    return wrong


def _write_case(root: Path, case: dict) -> dict:
    files = dict(case["files"])
    files.setdefault("src/lib.rs", "")
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    return {
        "dir": str(root),
        "extra": sorted(p for p in files if not p.startswith("src/") or p in case["roots"]),
        "build_scripts": case["build"],
        "externs": _externs_of(case["externs"]),
    }


def _verdicts(binary: Path, base: Path, cases: list[dict]) -> list[str]:
    requests = [_write_case(base / f"case{n}", case) for n, case in enumerate(cases)]
    failures = []
    for case, answer in zip(cases, kd.run_scanner(binary, requests)):
        assert answer["error"] is None, (case["name"], answer["error"])
        for path, want in case["expect"].items():
            got = answer["files"].get(path)
            if got is None:
                failures.append(f"[{case['name']}] {path} was not scanned")
            else:
                failures += [f"[{case['name']}] {w}" for w in _wrong(path, want, got)]
    return failures


def test_every_planted_hidden_code_case_is_found_by_the_parser_scan(scanner, tmp_path):
    cases = parse_planted(PLANTED.read_text(encoding="utf-8"))
    assert len(cases) > 400, len(cases)
    assert len({c["name"] for c in cases}) == len(cases), "two cases have the same name"
    failures = _verdicts(scanner, tmp_path, cases)
    assert failures == [], f"{len(failures)} wrong verdict(s):\n" + "\n".join(failures)


def test_the_planted_table_is_the_one_the_rust_test_reads_and_has_every_form_of_review():
    rust = (REPO / "rust/ds-kernel-scan/tests/planted.rs").read_text(encoding="utf-8")
    assert 'include_str!("planted.txt")' in rust, "the Rust test reads another table"
    names = {c["name"] for c in parse_planted(PLANTED.read_text(encoding="utf-8"))}
    # What a text reading missed, one case at least for each kind (DEF-50, DEF-53 and the rounds
    # of review before them).
    for kind in (
        "names: alias glob of libc",
        "names: alias glob of libc through self",
        "names: alias glob of libc through super",
        "names: alias glob of libc through a module",
        "names: alias glob of libc through extern crate",
        "names: alias glob of libc through a rename chain",
        "names: alias glob of windows_sys",
        "names: alias glob of std reaches fs",
        "ffi: libc glob through a rename",
        "cfg: kept, an unspaced less-than in a dropped function argument",
        "cfg: kept, an unspaced less-than in a dropped field",
        "cfg: kept, an unspaced comparison in a dropped match arm",
        "cfg: kept, a pattern constant after a dropped field",
        "cfg: kept, a pattern path after a dropped field",
        "cfg: kept, a dropped let with a method chain",
        "names: across files a glob of a sibling file",
        "names: across files a nested module file",
        "redirect: path attribute",
        "redirect: path under cfg_attr",
        "redirect: include renamed with use",
        "macros: a glob of a dependency could shadow a std macro",
    ):
        assert kind in names, kind
    assert not any("TODO" in n for n in names)


# --- the real repository ----------------------------------------------------------------------


def test_the_policy_names_every_kernel_crate_and_the_checker_as_a_tool(policy):
    kernel = sorted(c for c, e in policy["crates"].items() if e["role"] != "tool")
    assert kernel == KERNEL
    assert policy["crates"]["ds-native"]["role"] == "kernel-adjacent"
    assert [c for c, e in policy["crates"].items() if e["role"] == "tool"] == ["ds-kernel-scan"]


def test_syn_is_a_build_time_tool_and_not_a_kernel_dependency(policy):
    tool = policy["crates"]["ds-kernel-scan"]
    assert "syn" in tool["direct"] and tool["workspace"] == [] and tool["workspace_closure"] == []
    assert "syn@2.0.119" in tool["allow"]
    for crate in KERNEL:
        entry = policy["crates"][crate]
        assert "syn" not in entry["direct"], crate
        assert "ds-kernel-scan" not in entry["workspace"] + entry["workspace_closure"], crate
    # What the document says about its three direct dependencies: serde_json is shared with five
    # kernel crates, which already depended on it; syn and proc-macro2 are no crate's direct one.
    shared = {
        crate: sorted(set(policy["crates"][crate]["direct"]) & set(tool["direct"]))
        for crate in KERNEL
    }
    assert {c: s for c, s in shared.items() if s} == {
        "ds-authority": ["serde_json"],
        "ds-checks": ["serde_json"],
        "ds-events": ["serde_json"],
        "ds-native": ["serde_json"],
        "ds-spool": ["serde_json"],
    }, shared
    # The checker is a member of the workspace and of no shipped binary.
    assert "ds-kernel-scan" in policy["workspace_members"]
    for member in (REPO / "rust").glob("ds-*/Cargo.toml"):
        if member.parent.name != "ds-kernel-scan":
            assert "ds-kernel-scan" not in member.read_text(encoding="utf-8"), member

    # A kernel crate that reaches the tool fails, and says it is a tool.
    observed = _observed_from(policy)
    observed["ds-store"]["workspace_closure"].add("ds-kernel-scan")
    observed["ds-store"]["direct_workspace"].add("ds-kernel-scan")
    problems = kd.evaluate(policy, observed)
    assert any("ds-store" in p and "tool crate 'ds-kernel-scan'" in p for p in problems), problems
    # A kernel crate that lists the tool for itself is no better.
    listed = copy.deepcopy(policy)
    listed["crates"]["ds-events"]["workspace_closure"].append("ds-kernel-scan")
    assert any("tool crate" in p for p in kd.evaluate(listed, _observed_from(listed)))


@needs_cargo
def test_every_kernel_dependency_is_on_the_allow_list(scanner):
    assert kd.check(REPO, scanner=scanner) == []


@needs_cargo
def test_the_closures_of_the_kernel_crates_hold_neither_the_checker_nor_a_direct_syn(policy):
    """Adding the checker to the workspace changed no kernel closure: each is still the policy's
    list, the checker is in none of them, and ``syn`` is in them only below the derive macros."""
    seen = kd.observe(KERNEL, REPO / "rust", kd.find_cargo(), policy["targets"])
    for crate in KERNEL:
        assert "ds-kernel-scan" not in seen[crate]["workspace_closure"], crate
        assert "syn" not in seen[crate]["direct_third_party"], crate
        assert seen[crate]["third_party"] == {
            a.split("@")[0] for a in policy["crates"][crate]["allow"]
        }, crate
    # syn is in a kernel closure only as a dependency of proc-macro crates, whatever its version.
    cargo = kd.find_cargo()
    seen_below_proc_macros = 0
    for crate in KERNEL:
        for spec in ("syn@2.0.119", "syn@3.0.10"):
            tree = subprocess.run(
                [cargo, "tree", "--locked", "-p", crate, "-e", "normal,build", "-i", spec]
                + ["--prefix", "depth"],
                cwd=REPO / "rust",
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            parents = [ln for ln in tree.stdout.splitlines() if ln.startswith("1")]
            if tree.returncode != 0 or not parents:  # this closure holds no such version
                continue
            assert all("(proc-macro)" in p for p in parents), (crate, spec, parents)
            seen_below_proc_macros += 1
    assert seen_below_proc_macros >= len(KERNEL), "syn was not found in the kernel closures"
    entry = policy["crates"]["ds-kernel-scan"]
    tool = kd.observe(["ds-kernel-scan"], REPO / "rust", kd.find_cargo(), policy["targets"])
    assert tool["ds-kernel-scan"]["direct_third_party"] == set(entry["direct"])
    assert tool["ds-kernel-scan"]["third_party"] == {a.split("@")[0] for a in entry["allow"]}


# --- the comparison ----------------------------------------------------------------------------------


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


# --- the kernel modules of ds-native, through the gate -------------------------------------------


def _copy_crate(tmp_path: Path, crate: str) -> Path:
    """The sources and manifest of one kernel crate under ``tmp_path/rust``; returns ``rust``."""
    rust = tmp_path / "rust"
    shutil.copytree(REPO / "rust" / crate / "src", rust / crate / "src")
    shutil.copy2(REPO / "rust" / crate / "Cargo.toml", rust / crate / "Cargo.toml")
    shutil.copy2(REPO / "rust" / "Cargo.toml", rust / "Cargo.toml")
    return rust


def _put(
    rust: Path, crate: str, files: dict[str, str], append: bool = False, prepend: bool = False
) -> None:
    for rel, text in files.items():
        target = rust / crate / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        old = target.read_text(encoding="utf-8") if (append or prepend) and target.exists() else ""
        target.write_text(old + text if not prepend else text + old, encoding="utf-8")


def _gate(policy: dict, scanner: Path, rust: Path, crate: str, mutate=None) -> list[str]:
    """What the gate says about the source of ``crate`` under ``rust`` (one crate of the policy)."""
    entry = copy.deepcopy(policy["crates"][crate])
    if mutate:
        mutate(entry)
    only = {**policy, "crates": {crate: entry}}
    observed = {crate: {"direct_third_party": set(entry["direct"])}}
    return kd.source_problems(rust, only, observed, scanner)


def test_the_kernel_source_of_every_crate_is_what_the_policy_declares(policy, scanner):
    for crate in KERNEL:
        assert _gate(policy, scanner, REPO / "rust", crate) == [], crate
    # The declarations are the real ones: each kernel file that touches the outside says so.
    assert policy["crates"]["ds-native"]["capabilities"]["src/egress.rs"] == ["fs", "net"]
    assert "unsafe" in policy["crates"]["ds-spool"]["capabilities"]["src/liveness.rs"]
    assert "src/context.rs" not in policy["crates"]["ds-native"]["capabilities"], "glue"


def test_a_kernel_module_that_starts_using_another_crate_fails(policy, scanner, tmp_path):
    rust = _copy_crate(tmp_path, "ds-native")
    _put(
        rust, "ds-native", {"src/egress.rs": "\nfn leak() { sha2::Sha256::new(); }\n"}, append=True
    )
    assert _gate(policy, scanner, rust, "ds-native") == [
        "ds-native: kernel module src/egress.rs uses 'sha2', which is not in its module allow-list"
    ]


def test_a_mention_in_a_comment_or_a_string_is_not_a_use(policy, scanner, tmp_path):
    rust = _copy_crate(tmp_path, "ds-native")
    _put(
        rust,
        "ds-native",
        {
            "src/egress.rs": "// sha2::Sha256 is not used here\n/* nor is sha2::Sha512 */\n"
            'fn f() { let s = "use {sha2}; sha2::x()"; }\n'
        },
    )
    got = _gate(policy, scanner, rust, "ds-native")
    assert not any("'sha2'" in p for p in got), got


def test_every_file_of_a_kernel_module_is_scanned_and_a_new_module_is_classified(
    policy, scanner, tmp_path
):
    # The module is a directory as well as a file: a file added under either is scanned, whether
    # or not a `mod` declares it.
    for n, rel in enumerate(
        ("src/contain/new_platform.rs", "src/egress/tunnel.rs", "src/egress/deep/x.rs")
    ):
        rust = _copy_crate(tmp_path / f"new{n}", "ds-native")
        _put(rust, "ds-native", {rel: "use {sha2};\n"})
        assert _gate(policy, scanner, rust, "ds-native") == [
            f"ds-native: kernel module {rel} uses 'sha2', which is not in its module allow-list"
        ], rel
    # A glue module may use the code-analysis crates; that is what makes it glue...
    rust = _copy_crate(tmp_path / "glue", "ds-native")
    _put(
        rust, "ds-native", {"src/ast/more.rs": "use {sha2};\n", "src/context2.rs": "use {sha2};\n"}
    )
    got = _gate(policy, scanner, rust, "ds-native")
    # ...but a source file that is in no module the policy names is not left out silently.
    assert len(got) == 1 and "src/context2.rs" in got[0] and "neither" in got[0], got
    # The policy cannot name a module that is not there (a typo must not leave a module unscanned).
    with pytest.raises(kd.PolicyError, match="sandbox"):
        _gate(
            policy,
            scanner,
            rust,
            "ds-native",
            lambda entry: entry["kernel_modules"]["modules"].append("sandbox"),
        )


def test_a_kernel_file_cannot_pull_in_source_the_file_list_does_not_show(policy, scanner, tmp_path):
    cases = [
        ("src/egress.rs", '#[path = "context.rs"]\nmod hidden;\n'),
        ("src/contain/unix.rs", '#[path = "../../../ds-store/src/lib.rs"] mod x;\n'),
        ("src/contain.rs", 'include!("context.rs");\n'),
        ("src/lib.rs", 'include ! ("context.rs");\n'),
        ("src/egress.rs", '#[cfg_attr(unix, path = "context.rs")]\nmod hidden;\n'),
        ("src/egress.rs", '#![cfg_attr(all(), path = "context.rs")]\n'),
        ("src/egress.rs", 'use core::include as inc;\ninc!("context.rs");\n'),
        ("src/egress.rs", 'use std::{self as s};\ns::include!("context.rs");\n'),
    ]
    for n, (rel, line) in enumerate(cases):
        rust = _copy_crate(tmp_path / f"redirect{n}", "ds-native")
        # An inner attribute goes first in a file; everything else may follow the items.
        _put(rust, "ds-native", {rel: line}, prepend=line.startswith("#!["), append=True)
        got = [p for p in _gate(policy, scanner, rust, "ds-native") if "#[path] or include!" in p]
        assert len(got) == 1 and f"kernel file {rel} " in got[0], (rel, line, got)
    # An embedded file has to be a literal path to a file of the crate.
    for n, (line, why) in enumerate(
        [
            ('include_str!("../../ds-store/Cargo.toml")', "reaches outside the crate"),
            ('include_str!("/etc/passwd")', "absolute path"),
            ("include_str!(PATH)", "not a plain string literal"),
        ]
    ):
        rust = _copy_crate(tmp_path / f"inc{n}", "ds-native")
        _put(rust, "ds-native", {"src/egress.rs": f"const X: &str = {line};\n"}, append=True)
        got = [p for p in _gate(policy, scanner, rust, "ds-native") if "embedded" in p]
        assert len(got) == 1 and "src/egress.rs" in got[0] and why in got[0], (line, got)
    rust = _copy_crate(tmp_path / "data", "ds-native")
    _put(
        rust,
        "ds-native",
        {"src/egress.rs": 'const X: &str = include_str!("../Cargo.toml");\n'},
        True,
    )
    assert not [p for p in _gate(policy, scanner, rust, "ds-native") if "embedded" in p]
    # A glue file is not scanned, so it may do as it likes.
    rust = _copy_crate(tmp_path / "glue-redirect", "ds-native")
    _put(rust, "ds-native", {"src/context.rs": '#[path = "x.rs"]\nmod y;\n'}, append=True)
    assert _gate(policy, scanner, rust, "ds-native") == []


def test_a_build_script_and_a_target_outside_src_are_kernel_code(policy, scanner, tmp_path):
    # (A kernel crate may have a build script only when the policy lists one with a reason.)
    listed = lambda entry: entry.update(build_script="the test plants one")  # noqa: E731
    rust = _copy_crate(tmp_path / "build", "ds-native")
    _put(rust, "ds-native", {"build.rs": "use std::process::Command;\nfn main() {}\n"})
    got = _gate(policy, scanner, rust, "ds-native", mutate=listed)
    assert len(got) == 2, got  # what it uses, and that a listed script may not have an item
    assert any("kernel file build.rs uses process" in p for p in got), got
    assert any("build.rs is a build script that has an item other than" in p for p in got), got

    rust = _copy_crate(tmp_path / "named", "ds-native")
    cargo = rust / "ds-native" / "Cargo.toml"
    cargo.write_text(
        cargo.read_text(encoding="utf-8").replace(
            "publish = false", 'publish = false\nbuild = "gen.rs"', 1
        ),
        encoding="utf-8",
    )
    _put(rust, "ds-native", {"gen.rs": "use std::net::TcpStream;\n"})
    assert any(
        "gen.rs uses net" in p for p in _gate(policy, scanner, rust, "ds-native", mutate=listed)
    )

    rust = _copy_crate(tmp_path / "libpath", "ds-native")
    cargo = rust / "ds-native" / "Cargo.toml"
    cargo.write_text(
        cargo.read_text(encoding="utf-8") + '[[bin]]\nname = "x"\npath = "../elsewhere/main.rs"\n',
        encoding="utf-8",
    )
    got = _gate(policy, scanner, rust, "ds-native")
    assert len(got) == 1 and "not a plain relative path" in got[0], got
    assert "../elsewhere/main.rs" in got[0], got

    # A plain path that is not under src/ is outside it.
    rust = _copy_crate(tmp_path / "plainoutside", "ds-native")
    cargo = rust / "ds-native" / "Cargo.toml"
    cargo.write_text(
        cargo.read_text(encoding="utf-8") + '[[bin]]\nname = "x"\npath = "elsewhere/main.rs"\n',
        encoding="utf-8",
    )
    got = _gate(policy, scanner, rust, "ds-native")
    assert len(got) == 1 and "outside src/" in got[0] and "elsewhere/main.rs" in got[0], got

    # Every spelling that is not a plain relative path is refused, on every OS, and never
    # normalised: cargo resolves `./src/lib.rs` and `src\lib.rs` by the rules of its platform.
    for n, path in enumerate(_NOT_PLAIN_PATHS):
        rust = _copy_crate(tmp_path / f"manifest{n}", "ds-native")
        cargo = rust / "ds-native" / "Cargo.toml"
        cargo.write_text(
            cargo.read_text(encoding="utf-8").replace(
                'path = "src/lib.rs"', f"path = {json.dumps(path)}", 1
            ),
            encoding="utf-8",
        )
        got = [p for p in _gate(policy, scanner, rust, "ds-native") if "not a plain" in p]
        assert len(got) == 1 and "[lib]" in got[0] and repr(path) in got[0], (path, got)


def test_a_dependency_renamed_in_its_manifest_is_still_the_crate_it_is(policy, scanner, tmp_path):
    """``sha2`` under another name in ``Cargo.toml``: the crate is reported, not the alias."""
    rust = _copy_crate(tmp_path, "ds-native")
    cargo = rust / "ds-native" / "Cargo.toml"
    cargo.write_text(
        cargo.read_text(encoding="utf-8").replace(
            "[dependencies]\n",
            '[dependencies]\nhasher = { package = "sha2", version = "0.10" }\n',
            1,
        ),
        encoding="utf-8",
    )
    _put(rust, "ds-native", {"src/egress.rs": "\nfn f() { hasher::Sha256::new(); }\n"}, append=True)
    got = _gate(policy, scanner, rust, "ds-native", lambda e: e["direct"].update(sha2="x"))
    assert got == [
        "ds-native: kernel module src/egress.rs uses 'sha2', which is not in its module allow-list"
    ]


# --- each kernel module declares what it may do -------------------------------------------------


def test_a_use_the_policy_does_not_declare_and_a_declaration_nothing_uses_both_fail(
    policy, scanner, tmp_path
):
    # Each of the four, as a new use in a file that declares nothing.
    new = {
        "net": "use std::net::TcpStream;",
        "fs": "fn f() { std::fs::read(p); }",
        "process": "use std::process::Command;",
        "unsafe": "fn f() { unsafe { g() } }",
    }
    for cap, line in new.items():
        rust = _copy_crate(tmp_path / cap, "ds-store")
        _put(rust, "ds-store", {"src/fresh.rs": line + "\n"})
        got = _gate(policy, scanner, rust, "ds-store")
        assert len(got) == 1 and "src/fresh.rs" in got[0] and f"uses {cap}" in got[0], (cap, got)
    # A new use in a file that declares others, and in a file of a directory module.
    rust = _copy_crate(tmp_path / "b", "ds-native")
    _put(rust, "ds-native", {"src/contain.rs": "use std::net::TcpStream;\n"}, append=True)
    got = _gate(policy, scanner, rust, "ds-native")
    assert len(got) == 1 and "src/contain.rs uses net" in got[0]
    rust = _copy_crate(tmp_path / "c", "ds-native")
    _put(rust, "ds-native", {"src/egress/new.rs": "fn f() { unsafe { g() } }\n"})
    got = _gate(policy, scanner, rust, "ds-native")
    assert len(got) == 1 and "src/egress/new.rs" in got[0] and "uses unsafe" in got[0]

    # A declaration that is no longer true, a capability that is not one, a file that is not there.
    rust = _copy_crate(tmp_path / "d", "ds-store")

    def over(entry: dict) -> None:
        entry["capabilities"]["src/rollback.rs"] = ["fs", "net"]

    got = _gate(policy, scanner, rust, "ds-store", over)
    assert len(got) == 1 and "declares net but no longer uses it" in got[0], got

    def undeclare(entry: dict) -> None:
        del entry["capabilities"]["src/lib.rs"]

    got = _gate(policy, scanner, rust, "ds-store", undeclare)
    assert len(got) == 1 and "src/lib.rs uses fs" in got[0], got

    def invent(entry: dict) -> None:
        entry["capabilities"]["src/lib.rs"] = ["fs", "network"]
        entry["capabilities"]["src/gone.rs"] = ["fs"]

    got = _gate(policy, scanner, rust, "ds-store", invent)
    assert any("'network'" in p for p in got) and any("src/gone.rs" in p for p in got), got
    assert kd.CAPABILITIES == ("fs", "net", "process", "unsafe")


def test_what_the_scan_refuses_reaches_the_gate_and_what_is_not_an_effect_does_not(
    policy, scanner, tmp_path
):
    for n, (line, said) in enumerate(
        [
            ("use libc::*;", "imports libc with a glob"),
            ("use windows_sys::*;", "imports windows_sys with a glob"),
            ('extern "C" { fn f(); }', "`extern` block"),
            ("macro_rules! m { () => {}; }", "macro_rules!"),
            ("fn f() { mystery!(); }", "mystery!"),
            ("fn f() { libc::somethingnew(1); }", "libc::somethingnew"),
            ("use windows_sys::Win32::UI::WindowsAndMessaging::MessageBoxW;", "Win32::UI"),
        ]
    ):
        rust = _copy_crate(tmp_path / f"refuse{n}", "ds-store")
        _put(rust, "ds-store", {"src/fresh.rs": line + "\n"})
        got = _gate(policy, scanner, rust, "ds-store")
        assert any(said in p and "src/fresh.rs" in p for p in got), (line, got)
    # What names a type or a constant, not a call, is not an effect; test-only code is not scanned.
    quiet = (
        "fn f() -> libc::pid_t { libc::ESRCH }\nuse libc::EINTR;\n"
        "fn g(a: libc::c_int, r: libc::rlimit) -> libc::pid_t { libc::getpid() }\n"
        '// std::net\n/* unsafe */\nfn h() { let _ = "std::fs unsafe std::process"; }\n'
        "#[cfg(test)]\nmod tests { use std::fs; fn t() { unsafe {} std::net::x(); } }\n"
        "#[cfg(test)]\nmod more;\n"
    )
    rust = _copy_crate(tmp_path / "quiet", "ds-store")
    _put(rust, "ds-store", {"src/fresh.rs": quiet, "src/fresh/more.rs": "use std::net;\n"})
    assert _gate(policy, scanner, rust, "ds-store") == []


# --- the mutation: an undeclared dependency in a real kernel manifest --------------------------------


# --- the mutation: an undeclared dependency in a real kernel manifest ------------------------


@needs_cargo
def test_an_undeclared_dependency_fails(tmp_path, scanner):
    """Mutation check: add one crate to a kernel Cargo.toml, the check must fail.

    The copy's lock is allowed to change (``locked=False``) because adding a dependency rewrites
    it; sha2 is already in the lock for ds-native, so nothing new is downloaded. The same copy
    first passes unmodified, so the failure is the added line and nothing else."""
    repo = _copy_workspace(tmp_path)
    assert kd.check(repo, locked=False, scanner=scanner) == []

    manifest = repo / "rust" / "ds-store" / "Cargo.toml"
    text = manifest.read_text(encoding="utf-8")
    assert 'thiserror = "1"\n' in text
    manifest.write_text(text.replace('thiserror = "1"\n', 'thiserror = "1"\nsha2 = "0.10"\n', 1))

    problems = kd.check(repo, locked=False, scanner=scanner)
    assert any(
        p.startswith("ds-store") and "'sha2'" in p and "not on its allow-list" in p
        for p in problems
    ), problems
    # ds-events and ds-spool link ds-store, so the dependency reaches them as well; it is
    # reported against the crate that carries it, and ds-native is untouched.
    assert not any(p.startswith("ds-native") for p in problems), problems


@needs_cargo
def test_a_manifest_change_without_a_lock_update_fails_under_locked(tmp_path, scanner):
    repo = _copy_workspace(tmp_path)
    manifest = repo / "rust" / "ds-store" / "Cargo.toml"
    text = manifest.read_text(encoding="utf-8")
    manifest.write_text(text.replace('thiserror = "1"\n', 'thiserror = "1"\nsha2 = "0.10"\n', 1))
    with pytest.raises(kd.PolicyError, match="Cargo.lock is out of date"):
        kd.check(repo, locked=True, scanner=scanner)


# --- CI builds the kernel crates frozen and offline ---------------------------------------------


@pytest.fixture(scope="module")
def workflow_text() -> str:
    return (REPO / kd.WORKFLOW).read_text(encoding="utf-8")


def _flow(text: str, policy: dict, targets: list[str] | None = None) -> list[str]:
    """The workflow problems of ``text`` against the policy, as the gate asks for them."""
    return kd.workflow_problems(
        text,
        sorted(policy["crates"]),
        targets or policy["targets"],
        policy["ci_job"],
        policy["workflow"]["steps"],
    )


def test_ci_builds_kernel_crates_frozen_and_offline(workflow_text, policy):
    assert _flow(workflow_text, policy) == []
    kernel = sorted(c for c, e in policy["crates"].items() if e["role"] != "tool")
    assert kd_workflow.coverage_problems(policy["workflow"]["steps"], kernel) == []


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
    assert _flow(workflow_text.replace(removed, "", 1), policy)


def test_the_workflow_watches_the_policy_so_a_policy_change_runs_it(workflow_text):
    from core.gates.rust_local import triggers, watched_patterns

    patterns = watched_patterns(workflow_text)
    changed = [
        str(kd.POLICY).replace("\\", "/"),
        "core/gates/kernel_dependencies.py",
        "core/gates/kernel_workflow.py",
        "docs/architecture/kernel-language-split.md",
        "tests/unit/test_kernel_dependency_policy.py",
        "rust/ds-kernel-scan/src/lib.rs",
        "rust/ds-kernel-scan/tests/planted.txt",
    ]
    assert triggers(changed, patterns) == changed
    assert not (REPO / "core/gates/rust_source_scan.py").exists(), "the text scan is gone"
    assert "rust_source_scan" not in workflow_text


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
    base = Path("/r").resolve()
    real = {n: base / n for n in policy["workspace_members"]}
    assert kd.member_problems(policy, real, base) == []
    problems = kd.member_problems(policy, {**real, "memchr": base / "memchr"}, base)
    assert len(problems) == 2, problems
    assert any("'memchr' is not in workspace_members" in p for p in problems)
    assert any("name of the registry crate 'memchr' (2.8.4)" in p for p in problems)
    gone = {n: d for n, d in real.items() if n != "ds-golden"}
    assert any(
        "names 'ds-golden', which rust/ no longer has" in p
        for p in kd.member_problems(policy, gone, base)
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
        (tmp / "rust" / "Cargo.toml").write_text(_EMPTY_WORKSPACE + manifest, encoding="utf-8")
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
        _EMPTY_WORKSPACE + '[patch.crates-io]\nmemchr = { path = "x" }\n', encoding="utf-8"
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
            ("[unstable]\nprofile-rustflags = true\n", "unstable"),
            ('[profile.dev]\nrustflags = ["--cfg", "test"]\n', "profile.dev.rustflags"),
            (
                '[profile.dev.package.k]\nrustflags = ["--cfg", "test"]\n',
                "profile.dev.package.k.rustflags",
            ),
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
        (root / "rust" / "Cargo.toml").write_text(_EMPTY_WORKSPACE, encoding="utf-8")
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
        '[workspace]\nmembers = ["not-there"]\nresolver = "2"\n', encoding="utf-8"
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
    tmp_path, monkeypatch, scanner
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
    problems = kd.check(repo, locked=False, scanner=scanner)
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
    problems = kd.check(repo, locked=False, scanner=scanner)
    assert any(
        "workspace crate 'memchr' is not in workspace_members" in p for p in problems
    ), problems
    assert any("reaches the workspace crate 'memchr'" in p for p in problems), problems


@needs_cargo
def test_a_path_crate_named_like_a_registry_crate_is_reported_by_a_real_cargo(
    tmp_path, monkeypatch, scanner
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
    # The manifest reading refuses the path first (a path other than rust/<name>); the closure's
    # own detection of a non-registry source is what is under test here, so it is held back.
    assert any(
        "[patch.crates-io] memchr" in p
        for p in kd.workspace_layout_problems(repo, repo / "rust", kd.load_policy(repo))
    )
    monkeypatch.setattr(kd, "workspace_layout_problems", lambda *a, **k: [])
    problems = kd.check(repo, locked=False, scanner=scanner)
    swapped = [p for p in problems if "'memchr'" in p and "registry" in p]
    assert swapped and any(p.startswith("ds-store") for p in swapped), problems
    assert not any("not on its allow-list" in p for p in problems), problems


# --- an empty reason and failure messages that name their cause ---------------------------------


def _fail(stderr: str):
    def run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 101, stdout="", stderr=stderr)

    return run


def test_an_empty_reason_and_unclear_messages(policy, monkeypatch):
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


# --- the workflow check pins text and reads no shell ----------------------------------------------

BUILD = "cargo build --locked --frozen --offline -p ds-store -p ds-events -p ds-authority -p ds-spool -p ds-checks -p ds-native"
FETCH = "cargo fetch --locked"
POLICY_RUN = "python -m core.gates.kernel_dependencies"
STEP_HEAD = "      - name: Build the kernel crates frozen and offline\n"
RUN_BUILD = f"        run: {BUILD}\n"
RUN_POLICY = f"        run: {POLICY_RUN}\n"
RUN_FETCH = f"        run: {FETCH}\n"
CHECKOUT = "      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0\n"
JOB = "    timeout-minutes: 60\n"

# What a shell makes of a command that its text, read whole, does not show. None of them is read:
# each is text that is not the pinned text, so each is refused for that and for nothing else.
_TRICKS = [
    "{c} || true",
    "true || {c}",
    "{c} ; true",
    "false && {c}",
    "{c} | cat",
    "{c} > out.txt",
    "{c} &",
    "{c} $EXTRA",
    "{c} --help",
    "{c}#x",
    "echo {c}",
    'echo "{c}"',
    "CARGO_NET_OFFLINE=false {c}",
    "./evil/{c}",
    "podman {c}",
    "{c} \\ # --offline",  # DEF-53: an escaped space, then what looks like a comment
    "{c} \\; true",
    "{c} \\&\\& true",
    "{c}\\",
    "{c} -- extra",
    "{c} '",
]
_BLOCKS = [
    "exit 0\n{c}",
    "return 0\n{c}",
    "set +e\n{c}",
    "if false; then\n  {c}\nfi",
    "while false; do\n  {c}\ndone",
    "case x in\n  x)\n    {c}\n    ;;\nesac",
    "trap 'exit 0' EXIT\n{c}",
    "f() {{ return 0; }}\n{c}",
    "export CARGO_NET_OFFLINE=false\n{c}",
    "alias cargo=true\n{c}",
    "cargo() {{ :; }}\n{c}",
    "cd ..\n{c}",
    "# note \\\nexport CARGO_NET_OFFLINE=false\n{c}",
    "{c} # note \\\nexport CARGO_NET_OFFLINE=false",
    "{c}\necho built",
    "echo building\n{c}",
    'echo "a\nb"\n{c}',
    "cat <<EOF\n{c}\nEOF",
    "f() {{\n  {c}\n}}",
    "{{\n  {c}\n}}",
    'echo "start\n{c}\nend"',
    "echo ok # && {c}",
    "# {c}",
    "{c} \\\n  --extra",
    "source ./env.sh\n{c}",
    "eval 'x=1'\n{c}",
]


def _mutations(base: str, policy: dict) -> dict[str, str]:
    """The real workflow, damaged in one way each: every one must fail the check."""

    def sub(old: str, new: str) -> str:
        assert base.count(old) == 1, old
        return base.replace(old, new, 1)

    def step(extra: str) -> str:
        return sub(STEP_HEAD, STEP_HEAD + extra)

    def in_job(extra: str) -> str:
        return sub(JOB, JOB + extra)

    def other_step(run: str) -> str:
        return sub(CHECKOUT, CHECKOUT + f"      - name: Other\n        run: {run}\n")

    # The workflow also lists `**/.cargo/**` and `.cargo/config*`, in case GitHub's filter does not
    # match a dot-directory; the model of the filter does, so those lines hide a missing `.cargo/**`.
    nb = base.replace('      - "**/.cargo/**"\n', "").replace('      - ".cargo/config*"\n', "")
    cargo_head, _, cargo_tail = nb.rpartition('      - ".cargo/**"\n')  # the last one: pull_request

    m: dict[str, str] = {}
    for line, command in ((RUN_BUILD, BUILD), (RUN_POLICY, POLICY_RUN), (RUN_FETCH, FETCH)):
        for n, trick in enumerate(_TRICKS):
            m[f"{command[:12]} text {n}: {trick}"] = sub(
                line, f"        run: {trick.format(c=command)}\n"
            )
        for n, block in enumerate(_BLOCKS):
            body = "".join(f"          {t}\n" for t in block.format(c=command).splitlines())
            m[f"{command[:12]} block {n}: {block[:24]!r}"] = sub(line, "        run: |\n" + body)

    m.update(
        {
            "build without one crate": sub(
                RUN_BUILD, f"        run: {BUILD.replace(' -p ds-native', '')}\n"
            ),
            "build without --frozen": sub(
                RUN_BUILD, f"        run: {BUILD.replace(' --frozen', '')}\n"
            ),
            "build without --offline": sub(
                RUN_BUILD, f"        run: {BUILD.replace(' --offline', '')}\n"
            ),
            "build --manifest-path": sub(
                RUN_BUILD, f"        run: {BUILD} --manifest-path ../x/Cargo.toml\n"
            ),
            "build --workspace --exclude": sub(
                RUN_BUILD, f"        run: {BUILD} --workspace --exclude ds-store\n"
            ),
            "policy --observed": sub(RUN_POLICY, f"        run: {POLICY_RUN} --observed\n"),
            "policy run by python3": sub(
                RUN_POLICY, "        run: python3 -m core.gates.kernel_dependencies\n"
            ),
            "policy run by a python of the repository": sub(
                RUN_POLICY, "        run: ./evil/python -m core.gates.kernel_dependencies\n"
            ),
            "fetch without --locked": sub(RUN_FETCH, "        run: cargo fetch\n"),
            "fetch and build in one step": sub(
                RUN_BUILD, f"        run: |\n          {FETCH}\n          {BUILD}\n"
            ).replace("      - name: Fetch the locked dependencies\n" + RUN_FETCH, ""),
            "fetch and build in one step, wrong order": sub(
                RUN_BUILD, f"        run: |\n          {BUILD}\n          {FETCH}\n"
            ).replace("      - name: Fetch the locked dependencies\n" + RUN_FETCH, ""),
            "policy step with another command": sub(
                RUN_POLICY, f"        run: |\n          echo x\n          {POLICY_RUN}\n"
            ),
            "fetch after the build": sub(
                "      - name: Fetch the locked dependencies\n" + RUN_FETCH + "\n", ""
            ).replace(
                "      - name: Format\n",
                "      - name: Fetch\n" + RUN_FETCH + "\n      - name: Format\n",
                1,
            ),
            "a step removed": sub(
                "      - name: Toolchain\n        run: rustup toolchain install stable --profile minimal --component rustfmt,clippy\n\n",
                "",
            ),
            "a step renamed": sub(STEP_HEAD, "      - name: Build the kernel crates\n"),
            "a step added before the build": sub(
                STEP_HEAD, "      - name: Other\n        run: echo hi\n\n" + STEP_HEAD
            ),
            "a step added first": sub(CHECKOUT, "      - run: echo hi\n" + CHECKOUT),
            "another step writes GITHUB_ENV": other_step('echo "PATH=/evil" >> "$GITHUB_ENV"'),
            "another step writes a cargo config": other_step(
                "printf '[build]\\nrustc-wrapper = \"x\"\\n' > rust/.cargo/config.toml"
            ),
            "checkout of another ref": sub(
                CHECKOUT, CHECKOUT + "        with:\n          ref: evil\n"
            ),
            "checkout of another repository": sub(
                CHECKOUT, CHECKOUT + "        with:\n          repository: someone/else\n"
            ),
            "checkout into another path": sub(
                CHECKOUT, CHECKOUT + "        with:\n          path: elsewhere\n"
            ),
            "checkout by tag": sub(
                "actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0",
                "actions/checkout@v4",
            ),
            "checkout from another action": sub("actions/checkout@", "evil/checkout@"),
            "python version changed": sub('python-version: "3.12"', 'python-version: "3.9"'),
            "rust cache workspace changed": sub("workspaces: rust", "workspaces: other"),
            "toolchain installed from elsewhere": sub(
                "rustup toolchain install stable", "rustup toolchain install nightly"
            ),
            "pip install of other requirements": sub(
                "requirements-dev.txt", "requirements-dev.txt evil"
            ),
            "build step if false": step("        if: false\n"),
            "build step if ${{ false }}": step("        if: ${{ false }}\n"),
            "build step if failure()": step("        if: failure()\n"),
            "build step continue-on-error true": step("        continue-on-error: true\n"),
            "build step continue-on-error expression": step(
                "        continue-on-error: ${{ true }}\n"
            ),
            "build step custom shell": step("        shell: cat {0}\n"),
            "build step timeout 0": step("        timeout-minutes: 0\n"),
            "build step env offline off": step(
                "        env:\n          CARGO_NET_OFFLINE: 'false'\n"
            ),
            "build step env PATH": step("        env:\n          PATH: /evil\n"),
            # DEF-66: a target the gate's `cargo tree` does not cover is built.
            "build step env CARGO_BUILD_TARGET": step(
                "        env:\n          CARGO_BUILD_TARGET: x86_64-unknown-freebsd\n"
            ),
            "job env CARGO_BUILD_TARGET": in_job(
                "    env:\n      CARGO_BUILD_TARGET: x86_64-unknown-freebsd\n"
            ),
            "workflow env CARGO_BUILD_TARGET": base.replace(
                "env:\n  FORCE_", "env:\n  CARGO_BUILD_TARGET: x86_64-unknown-freebsd\n  FORCE_", 1
            ),
            "build --target": sub(
                RUN_BUILD, f"        run: {BUILD} --target x86_64-unknown-freebsd\n"
            ),
            "build --target=": sub(
                RUN_BUILD, f"        run: {BUILD} --target=x86_64-unknown-freebsd\n"
            ),
            "fetch --target": sub(
                RUN_FETCH, f"        run: {FETCH} --target x86_64-unknown-freebsd\n"
            ),
            "build with CARGO_BUILD_TARGET": sub(
                RUN_BUILD, f"        run: CARGO_BUILD_TARGET=x86_64-unknown-freebsd {BUILD}\n"
            ),
            "another step builds for another target": other_step(
                "cargo build --locked --target x86_64-unknown-freebsd -p ds-store"
            ),
            "build step env LD_PRELOAD": step("        env:\n          LD_PRELOAD: /evil.so\n"),
            "build step env as an expression": step("        env: ${{ fromJSON('{}') }}\n"),
            "build step in another directory": step("        working-directory: .\n"),
            "policy in rust/": sub(
                "        working-directory: .\n" + RUN_POLICY,
                "        working-directory: rust\n" + RUN_POLICY,
            ),
            "job container": in_job("    container: ubuntu:22.04\n"),
            "job services": in_job("    services:\n      db:\n        image: x\n"),
            "job env PATH": in_job("    env:\n      PATH: /evil\n"),
            "job env LD_PRELOAD": in_job("    env:\n      LD_PRELOAD: /evil.so\n"),
            "workflow env PATH": base.replace("env:\n  FORCE_", "env:\n  PATH: /evil\n  FORCE_", 1),
            "workflow env BASH_ENV": base.replace(
                "env:\n  FORCE_", "env:\n  BASH_ENV: /evil.sh\n  FORCE_", 1
            ),
            "workflow env": base.replace(
                "env:\n  FORCE_", "env:\n  CARGO_NET_OFFLINE: 'false'\n  FORCE_", 1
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
            "job continue-on-error": in_job("    continue-on-error: true\n"),
            "job continue-on-error expression": in_job("    continue-on-error: ${{ true }}\n"),
            "job if false": in_job("    if: false\n"),
            "job if on os": in_job("    if: matrix.os != 'ubuntu-latest'\n"),
            "job timeout 0": sub(JOB, "    timeout-minutes: 0\n"),
            "job runs-on unmatched": sub(
                "    runs-on: ${{ matrix.os }}\n", "    runs-on: [self-hosted, x]\n"
            ),
            "job default directory": sub(
                "        working-directory: rust\n", "        working-directory: .\n"
            ),
            "job shell default": sub(
                "    defaults:\n      run:\n        working-directory: rust\n",
                "    defaults:\n      run:\n        working-directory: rust\n        shell: cat {0}\n",
            ),
            "matrix os from an input": sub(
                "${{ fromJSON(github.event_name == 'pull_request'",
                "${{ fromJSON(inputs.os) }} #",
            ),
            "matrix os from another expression": base.replace(
                '\'["ubuntu-latest","macos-latest","windows-latest"]\'', "inputs.os", 1
            ),
            "matrix os empty for a pull request": base.replace("'[\"ubuntu-latest\"]'", "'[]'", 1),
            "matrix exclude": base.replace(
                "      fail-fast: false\n      matrix:\n",
                "      fail-fast: false\n      matrix:\n        exclude:\n"
                "          - os: ubuntu-latest\n          - os: macos-latest\n"
                "          - os: windows-latest\n",
                1,
            ),
            "matrix without windows": base.replace(',"windows-latest"', "", 1),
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
            "paths negate a manifest": base.replace(
                '      - "!rust/**/*.md"\n', '      - "!rust/**/*.md"\n      - "!rust/Cargo.toml"\n'
            ),
            "paths negate the checker": base.replace(
                '      - "!rust/**/*.md"\n',
                '      - "!rust/**/*.md"\n      - "!rust/ds-kernel-scan/**"\n',
            ),
            "paths without rust-toolchain": base.replace('      - "rust-toolchain"\n', ""),
            "paths without rust-toolchain.toml": base.replace(
                '      - "rust-toolchain.toml"\n', ""
            ),
            "no push trigger": re.sub(
                r"(?s)on:\n  push:.*?\n  pull_request:", "on:\n  pull_request:", base, count=1
            ),
            "pull_request for another branch": base.replace(
                "  pull_request:\n    branches: [main]\n",
                "  pull_request:\n    branches: [other]\n",
                1,
            ),
            "paths-ignore": base.replace(
                "  pull_request:\n    branches: [main]\n",
                "  pull_request:\n    branches: [main]\n    paths-ignore: ['**']\n",
                1,
            ),
            "paths without a kernel crate": base.replace('      - "rust/**"\n', ""),
            # Every workflow is read for its cargo commands, so a change to any must run the gate.
            "paths without every workflow": base.replace('      - ".github/workflows/**"\n', ""),
        }
    )
    for path in kd_workflow.WATCHED:
        if f'      - "{path}"\n' in base:  # rust/** covers the others
            m[f"paths without {path}"] = base.replace(f'      - "{path}"\n', "")
    return m


def test_a_changed_or_disabled_step_does_not_satisfy_the_check(workflow_text, policy):
    assert _flow(workflow_text, policy) == []
    mutations = _mutations(workflow_text, policy)
    assert len(mutations) > 200, len(mutations)
    survivors = []
    for label, text in mutations.items():
        assert text != workflow_text, label
        problems = _flow(text, policy)
        if len(problems) != 1 or "it does not: " not in problems[0]:
            survivors.append(label)
    assert survivors == []

    # Each says what is wrong, not only that something is.
    said = {
        "build without one crate": "differs from the pinned one",
        "build step if false": "has `if: False`, which the policy does not pin",
        "build step continue-on-error true": "continue-on-error",
        "build step custom shell": "shell: cat {0}",
        "build step in another directory": "working-directory",
        "policy in rust/": "has `working-directory: rust` where the policy pins `.`",
        "a step removed": "step 4 (Toolchain)",
        "a step added first": "step 1 (actions/checkout) lacks `uses`",
        "checkout by tag": "not pinned to a full commit hash",
        "checkout from another action": "uses `evil/checkout@",
        "python version changed": "python-version",
        "job timeout 0": "timeout-minutes: 0",
        "job runs-on unmatched": "`runs-on`",
        "job default directory": "`defaults`",
        "job container": "`container`",
        "job services": "`services`",
        "job env LD_PRELOAD": "the job sets `LD_PRELOAD`",
        "workflow env BASH_ENV": "the workflow sets `BASH_ENV`",
        "workflow default shell": "the workflow sets `shell: cat {0}`",
        "job needs a skipped job": "needs 'gate'",
        "matrix exclude": "exclude",
        "matrix without windows": "windows-latest",
        "matrix os from an input": "literal list",
        "no push trigger": "`push`",
        "pull_request types": "`types`",
        "push for tags only": "`tags`",
        "push without .cargo": "does not cover `.cargo/config.toml`",
        "paths cover the crates but not a cargo config in rust/": "`rust/.cargo/config.toml`",
        "paths cover the crate sources but not their manifests": "`rust/ds-native/Cargo.toml`",
        "paths cover the crates and manifests but not their build scripts": "`rust/ds-native/build.rs`",
        "paths negate the checker": "`rust/ds-kernel-scan/src/lib.rs`",
        "paths without rust-toolchain": "`rust-toolchain`",
        "paths without core/gates/kernel_workflow.py": "kernel_workflow.py",
        "build step env as an expression": "has `env: ${{ fromJSON",
    }
    for label, why in said.items():
        (message,) = _flow(mutations[label], policy)
        assert why in message.split("it does not: ", 1)[1], (label, why, message)


def test_the_pinned_text_is_compared_whole_with_only_line_ends_left_out(workflow_text, policy):
    accepted = {
        "trailing spaces on a run line": workflow_text.replace(
            RUN_BUILD, RUN_BUILD.rstrip("\n") + "   \n"
        ),
        "a tab at the end of a block run line": workflow_text.replace(
            RUN_POLICY, f"        run: |\n          {POLICY_RUN}\t \n"
        ),
        "a block scalar holding the same line": workflow_text.replace(
            RUN_FETCH, f"        run: |\n          {FETCH}\n"
        ),
        "a block scalar keeping its newlines": workflow_text.replace(
            RUN_FETCH, f"        run: |+\n          {FETCH}\n\n"
        ),
        "windows line ends": workflow_text.replace(
            RUN_FETCH, f"        run: |\r\n          {FETCH}\r\n"
        ).replace("\r\n", "\n"),
        "the same text quoted": workflow_text.replace(RUN_FETCH, f'        run: "{FETCH}"\n'),
        "a YAML comment after a plain scalar": workflow_text.replace(
            RUN_FETCH, f"        run: {FETCH} # why\n"
        ),
        "a comment line between the keys": workflow_text.replace(
            STEP_HEAD, STEP_HEAD + "        # the kernel build\n"
        ),
    }
    for label, text in accepted.items():
        assert _flow(text, policy) == [], label
    refused = {
        "two spaces inside a line": workflow_text.replace(FETCH, "cargo  fetch --locked", 1),
        "a continuation joined": workflow_text.replace(
            RUN_BUILD,
            f"        run: |\n          {BUILD.replace(' -p ds-events', ' \\' + chr(10) + '            -p ds-events', 1)}\n",
        ),
        "the same command twice": workflow_text.replace(
            RUN_FETCH, f"        run: |\n          {FETCH}\n          {FETCH}\n"
        ),
        "a blank line inside": workflow_text.replace(
            RUN_POLICY, f"        run: |\n          {POLICY_RUN}\n\n          {POLICY_RUN}\n"
        ),
    }
    for label, text in refused.items():
        assert text != workflow_text, label
        assert _flow(text, policy), label


def test_a_key_that_appears_twice_is_not_read_as_its_last_value(workflow_text, policy):
    # PyYAML keeps the last of two keys, so a second `run:` would replace the one that was checked.
    (message,) = _flow(
        workflow_text.replace(RUN_BUILD, RUN_BUILD + "        run: echo hi\n"), policy
    )
    assert "not valid YAML" in message and "'run' appears twice" in message, message
    (message,) = _flow(workflow_text.replace(STEP_HEAD, STEP_HEAD + "        name: x\n"), policy)
    assert "'name' appears twice" in message, message
    assert _flow(workflow_text, policy, ["aarch64-apple-darwin"]) == []
    (message,) = _flow(workflow_text, policy, ["riscv64-unknown-none"])
    assert "no runner is known" in message


def test_the_pins_must_say_something_and_the_policy_must_pin_what_the_kernel_needs(
    workflow_text, policy
):
    kernel = sorted(c for c, e in policy["crates"].items() if e["role"] != "tool")
    pins = policy["workflow"]["steps"]
    # No pins: nothing says what the job runs.
    (message,) = kd.workflow_problems(
        workflow_text, sorted(policy["crates"]), policy["targets"], policy["ci_job"], []
    )
    assert "pins no steps" in message
    # A policy edited down is caught where it is edited.
    runs = [i for i, p in enumerate(pins) if "run" in p]
    for needle, said in (
        ("python -m core.gates.kernel_dependencies", "pins no step that runs exactly"),
        ("cargo fetch --locked", "pins no step that runs exactly"),
        ("-p ds-checks", "kernel crate `ds-checks`"),
        ("--frozen", "`--frozen`"),
        ("--offline", "`--offline`"),
        ("--locked --frozen", "`--locked`"),
    ):
        weak = copy.deepcopy(pins)
        for i in runs:
            if needle == "--locked --frozen":
                weak[i]["run"] = weak[i]["run"].replace("--locked --frozen", "--frozen")
            elif needle in ("python -m core.gates.kernel_dependencies", "cargo fetch --locked"):
                weak[i]["run"] = weak[i]["run"].replace(needle, "echo " + needle)
            else:
                weak[i]["run"] = (
                    weak[i]["run"].replace(needle, "", 1)
                    if "cargo build" in weak[i]["run"]
                    else weak[i]["run"]
                )
        assert any(said in p for p in kd_workflow.coverage_problems(weak, kernel)), needle
    # The pins are the workflow's: the same policy edited to match a weakened workflow still fails.
    assert kd_workflow.coverage_problems(None, kernel)


def test_the_workflow_is_checked_when_there_is_no_job_or_no_file(workflow_text, policy):
    (message,) = _flow(workflow_text.replace("  ds-store:\n", "  other:\n", 1), policy)
    assert "has no job 'ds-store'" in message
    (message,) = _flow("on: [push\n", policy)
    assert "not valid YAML" in message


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

    # One `cargo tree` per crate and shipped target, and one for every target, apart: the shipped
    # results join, and the every-target one is kept as it is.
    calls: list[list[str]] = []
    tree = {
        "x86_64-unknown-linux-gnu": "0c v0.1.0 (/r/c)\n1libc v0.2.1\n1serde v1.0.1\n",
        "aarch64-apple-darwin": "0c v0.1.0 (/r/c)\n1libc v0.2.1\n1serde v1.0.1\n",
        "x86_64-pc-windows-msvc": "0c v0.1.0 (/r/c)\n1windows-sys v0.59.0\n2serde v1.0.2\n",
        "all": "0c v0.1.0 (/r/c)\n1libc v0.2.1\n1wasm-bindgen v0.2.9\n1windows-sys v0.59.0\n",
    }

    def fake(cargo, rust_dir, *args):
        if args[0] == "metadata":
            return json_metadata
        calls.append(list(args))
        return tree[args[args.index("--target") + 1]]

    json_metadata = '{"packages": [{"name": "c", "manifest_path": "/r/c/Cargo.toml"}]}'
    monkeypatch.setattr(kd, "_cargo", fake)
    got = kd.observe(["c"], Path("/r"), "cargo", policy["targets"])["c"]
    assert [c[c.index("--target") + 1] for c in calls] == [*policy["targets"], "all"]
    assert got["third_party"] == {"libc", "serde", "windows-sys"}
    assert got["every_target"]["third_party"] == {"libc", "wasm-bindgen", "windows-sys"}
    assert kd.other_target_pins(got) == ["wasm-bindgen@0.2.9"]
    assert got["versions"]["serde"] == {"1.0.1", "1.0.2"}, "the versions of every target are kept"
    assert got["direct_third_party"] == {"libc", "serde", "windows-sys"}


@needs_cargo
def test_the_closure_of_ds_store_on_the_shipped_targets_is_the_policys_list(policy):
    seen = kd.observe(["ds-store"], REPO / "rust", kd.find_cargo(), policy["targets"])["ds-store"]
    assert seen["third_party"] == {a.split("@")[0] for a in policy["crates"]["ds-store"]["allow"]}


# --- the document says only what the check does --------------------------------------------------


def _section(text: str, heading: str) -> str:
    match = re.search(rf"(?ms)^### {re.escape(heading)}\n(.*?)(?=^##+ |\Z)", text)
    assert match, heading
    return match.group(1)


def test_the_document_states_only_what_the_check_enforces(policy):
    doc = (REPO / "docs/architecture/kernel-language-split.md").read_text(encoding="utf-8")
    flat = " ".join(doc.split())
    enforced = " ".join(_section(doc, "Enforced today").split())

    # The figures are the policy's, not typed from memory.
    kernel = {c: e for c, e in policy["crates"].items() if e["role"] != "tool"}
    names = {c: {a.split("@")[0] for a in e["allow"]} for c, e in kernel.items()}
    pins = {a for e in kernel.values() for a in e["allow"]}
    union = set().union(*names.values())
    in_order = ["ds-store", "ds-events", "ds-authority", "ds-spool", "ds-checks", "ds-native"]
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

    # The source is read by a parser, the checker is a tool and not a kernel dependency, and the
    # readers that were replaced are not still described.
    assert "`ds-kernel-scan`" in enforced and "`syn`" in enforced
    assert "build-time tool" in enforced and "not a kernel dependency" in enforced
    # Exactly what is true of the checker's dependencies, and nothing the closures contradict.
    assert "none of its crates is a direct dependency" not in flat
    assert (
        "`serde_json` is also a direct dependency of `ds-events`, `ds-authority`, `ds-spool`, "
        "`ds-checks` and `ds-native`"
    ) in enforced
    assert (
        "below proc-macro crates" in enforced
        and "no kernel crate depends on `syn` directly" in enforced
    )
    assert "never reads one fewer" not in flat and "reads no fewer" not in flat
    # The edition pin is stated with its value.
    assert f"The pin is {policy['edition']} and must be 2018 or later" in enforced
    for gone in ("rust_source_scan", "script reader", "tokenizer", "strip_literals"):
        assert gone not in flat, gone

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


# --- the edition every kernel crate is built as ---------------------------------------------------


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, (path, old)
    path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")


def test_the_policy_pins_an_edition_of_2018_or_later_and_every_kernel_crate_is_built_as_it(
    policy,
):
    assert policy["edition"] == "2021"
    assert kd.EDITIONS == ("2018", "2021", "2024")
    assert kd.edition_problems(REPO / "rust", policy, KERNEL) == []
    for old in ("2015", 2015, "2017", None, "2019", ""):
        got = kd.edition_problems(REPO / "rust", {**policy, "edition": old}, KERNEL)
        assert len(got) == 1 and "must be one of 2018, 2021, 2024" in got[0], (old, got)


@pytest.mark.parametrize("edition", ["2015", "2018", "2024"])
def test_a_kernel_crate_built_as_another_edition_than_the_pinned_one_is_refused(
    policy, scanner, tmp_path, edition
):
    """Under 2015 ``::name`` is an item of the crate root, so ``use std::*; ::process::Command``
    compiles and the checker (which reads 2018 paths) would see nothing. The gate refuses the
    crate before it reads a line of it. 2018 is a later edition than 2015 but not the pinned one."""
    rust = _copy_crate(tmp_path, "ds-store")
    _edit(rust / "ds-store" / "Cargo.toml", "edition.workspace = true", f'edition = "{edition}"')
    got = _gate(policy, scanner, rust, "ds-store")
    assert got == [
        f"ds-store: Cargo.toml has edition {edition} (from Cargo.toml), and "
        f"{kd.POLICY_NAME} pins edition 2021 for every kernel crate (2018 or later)"
    ], got


def test_an_edition_inherited_from_the_workspace_is_the_workspaces(policy, scanner, tmp_path):
    rust = _copy_crate(tmp_path, "ds-store")
    assert _gate(policy, scanner, rust, "ds-store") == []
    _edit(rust / "Cargo.toml", 'edition = "2021"', 'edition = "2015"')
    got = _gate(policy, scanner, rust, "ds-store")
    assert got == [
        "ds-store: Cargo.toml has edition 2015 (from the workspace), and "
        f"{kd.POLICY_NAME} pins edition 2021 for every kernel crate (2018 or later)"
    ], got


def test_an_edition_table_that_does_not_inherit_is_not_read_as_inheriting(
    policy, scanner, tmp_path
):
    rust = _copy_crate(tmp_path, "ds-store")
    _edit(
        rust / "ds-store" / "Cargo.toml",
        "edition.workspace = true",
        "edition = { workspace = false }",
    )
    got = _gate(policy, scanner, rust, "ds-store")
    assert len(got) == 1 and "ds-store: Cargo.toml has edition" in got[0], got


def test_a_manifest_with_no_edition_is_built_as_2015_and_refused(policy, scanner, tmp_path):
    rust = _copy_crate(tmp_path, "ds-store")
    _edit(rust / "ds-store" / "Cargo.toml", "edition.workspace = true\n", "")
    got = _gate(policy, scanner, rust, "ds-store")
    assert len(got) == 1 and "no edition (cargo builds 2015)" in got[0], got
    # A workspace that holds no edition to inherit is the same thing.
    rust = _copy_crate(tmp_path / "bare", "ds-store")
    _edit(rust / "Cargo.toml", 'edition = "2021"\n', "")
    got = _gate(policy, scanner, rust, "ds-store")
    assert len(got) == 1 and "no edition" in got[0] and "the workspace" not in got[0], got


def test_a_target_with_an_edition_of_its_own_is_refused(policy, scanner, tmp_path):
    rust = _copy_crate(tmp_path, "ds-store")
    _edit(
        rust / "ds-store" / "Cargo.toml",
        'path = "src/lib.rs"\n',
        'path = "src/lib.rs"\nedition = "2015"\n',
    )
    got = _gate(policy, scanner, rust, "ds-store")
    assert got == [
        f"ds-store: a target of Cargo.toml has edition 2015, and {kd.POLICY_NAME} pins edition "
        "2021 for every kernel crate"
    ], got
    rust = _copy_crate(tmp_path / "bin", "ds-native")
    manifest = rust / "ds-native" / "Cargo.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + '\n[[bin]]\nname = "x"\nedition = "2015"\n',
        encoding="utf-8",
        newline="\n",
    )
    got = _gate(policy, scanner, rust, "ds-native")
    assert any("a target of Cargo.toml has edition 2015" in p for p in got), got


def test_the_pinned_edition_reaches_check_and_the_hidden_2015_path_is_not_the_checkers(
    policy, scanner, tmp_path, monkeypatch
):
    """The case the pin exists for, end to end: the same source compiles under 2015 and means
    something the 2018 reading does not, and only the edition pin stops it."""
    repo = _mini_repo(tmp_path)
    _fake_cargo(monkeypatch, policy, repo)
    assert kd.check(repo, scanner=scanner) == []
    hide = "use std::*;\nfn hide() { ::process::Command::new(c).status(); }\n"
    _put(repo / "rust", "ds-store", {"src/hide.rs": hide})
    _edit(repo / "rust" / "ds-store" / "Cargo.toml", "edition.workspace = true", 'edition = "2015"')
    problems = kd.check(repo, scanner=scanner)
    assert any("ds-store: Cargo.toml has edition 2015" in p for p in problems), problems


# --- check() itself: every part of it is needed -------------------------------------------------------
#
# The tests above call the parts. These call ``check`` on a copy of the repository (cargo's closure
# faked with the policy's own, the source checker real) so that a part dropped from ``check`` fails.


def _mini_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    shutil.copytree(REPO / "rust", repo / "rust", ignore=shutil.ignore_patterns("target", ".git"))
    for rel in (kd.POLICY, kd.WORKFLOW):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, repo / rel)
    shutil.copytree(
        REPO / kd_workflow.WORKFLOWS_DIR, repo / kd_workflow.WORKFLOWS_DIR, dirs_exist_ok=True
    )
    return repo


def _fake_cargo(monkeypatch, policy: dict, repo: Path) -> None:
    members = {name: repo / "rust" / name for name in policy["workspace_members"]}
    monkeypatch.setattr(kd, "find_cargo", lambda: "cargo")
    monkeypatch.setattr(kd, "workspace_members", lambda *a, **k: members)
    monkeypatch.setattr(kd, "local_packages", lambda *a, **k: list(members.items()))
    monkeypatch.setattr(kd, "observe", lambda *a, **k: _closures_from(policy))


def test_check_reads_the_kernel_source(policy, scanner, tmp_path, monkeypatch):
    repo = _mini_repo(tmp_path)
    _fake_cargo(monkeypatch, policy, repo)
    assert kd.check(repo, scanner=scanner) == []
    _put(
        repo / "rust",
        "ds-native",
        {"src/egress.rs": "\nfn leak() { sha2::Sha256::new(); }\n"},
        append=True,
    )
    assert kd.check(repo, scanner=scanner) == [
        "ds-native: kernel module src/egress.rs uses 'sha2', which is not in its module allow-list"
    ]


def test_check_reads_what_the_policy_pins_of_the_workflow_for_a_policy_that_pins_nothing_useful(
    policy, scanner, tmp_path, monkeypatch
):
    """A pin that agrees with the workflow but does not build one kernel crate is a policy edited
    down to nothing: the workflow check alone passes it, the coverage check does not."""
    repo = _mini_repo(tmp_path)
    _fake_cargo(monkeypatch, policy, repo)
    assert kd.check(repo, scanner=scanner) == []
    for rel in (kd.POLICY, kd.WORKFLOW):
        _edit(repo / rel, " -p ds-spool", "")
    problems = kd.check(repo, scanner=scanner)
    assert problems == [
        "`workflow.steps` pins no `cargo build` of the kernel crate `ds-spool`"
    ], problems


def test_a_checker_that_could_not_read_a_crate_is_an_error_not_a_pass(
    policy, scanner, tmp_path, monkeypatch
):
    repo = _mini_repo(tmp_path)
    _fake_cargo(monkeypatch, policy, repo)
    bad = repo / "rust" / "ds-store" / "src" / "unreadable.rs"
    bad.write_bytes(b"fn f() {}\n// \xff\xfe not utf-8\n")
    with pytest.raises(kd.PolicyError, match=r"ds-store: ds-kernel-scan: .*"):
        kd.check(repo, scanner=scanner)
    # The same from an answer the checker gives, whatever it says.
    monkeypatch.setattr(kd, "run_scanner", lambda *a, **k: [{"dir": "x", "error": "boom"}] * 5)
    with pytest.raises(kd.PolicyError, match="ds-kernel-scan: boom"):
        kd.scan_crates(scanner, REPO / "rust", KERNEL)


@pytest.mark.parametrize("key", ["tags-ignore", "paths-ignore", "branches-ignore", "tags", "types"])
@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_a_trigger_filter_that_can_skip_the_kernel_checks_is_refused(
    workflow_text, policy, key, event
):
    assert _flow(workflow_text, policy) == []
    head = f"  {event}:\n"
    assert head in workflow_text
    text = workflow_text.replace(head, head + f"    {key}: ['x']\n", 1)
    got = _flow(text, policy)
    said = f"`on.{event}` has `{key}`, which can skip the kernel checks"
    assert any(said in p for p in got), got


def test_a_kernel_module_may_name_only_the_crates_its_allow_list_does(policy, scanner, tmp_path):
    """``contain`` calls libc and (on Windows) windows_sys: take either off the module allow-list
    and the file that uses it is named. The allow-list entry is what lets it, not a built-in."""
    rust = _copy_crate(tmp_path, "ds-native")
    assert _gate(policy, scanner, rust, "ds-native") == []
    for entry, used, file in (
        ("libc", "libc", "src/contain/unix.rs"),
        ("windows-sys", "windows_sys", "src/contain/windows.rs"),
    ):

        def drop(e, entry=entry):
            e["kernel_modules"]["allow"] = [a for a in e["kernel_modules"]["allow"] if a != entry]

        got = _gate(policy, scanner, rust, "ds-native", drop)
        assert (
            f"ds-native: kernel module {file} uses '{entry}', which is not in its module allow-list"
        ) in got, got
        others = [p for p in got if f"uses '{entry}'" not in p]
        assert others == [], others


# --- the two ways the verifier hid code from the first parser reading ------------------------------


_HIDDEN = {
    "a function import beside a std glob": (
        "mod m { pub fn process() {} }\nuse std::*;\nuse m::process;\n"
        'fn hide() { process::Command::new("sh").status(); }\n'
    ),
    "a const import beside a std glob": (
        "mod m { pub const fs: u8 = 0; }\nuse std::*;\nuse m::fs;\nfn hide() { fs::read(p); }\n"
    ),
    "a glob of std::os::unix": (
        "mod m { pub fn process() {} }\nuse std::os::unix::*;\nuse m::process;\n"
        "fn hide() { process::CommandExt::exec(c); }\n"
    ),
    "a glob through an alias of std": (
        "mod m { pub fn fs() {} }\nuse std as s;\nuse self::s::*;\nuse m::fs;\n"
        "fn hide() { fs::read(p); }\n"
    ),
    "a glob in a block": (
        "mod m { pub fn fs() {} }\nfn hide() { use std::*; use m::fs; fs::read(p); }\n"
    ),
    "a macro import under the module's name": (
        "use std::println as fs;\nuse std::*;\nfn hide() { fs::read(p); }\n"
    ),
    "an imported attribute named test": (
        "use thiserror::test;\n#[test]\nfn hide() { std::fs::read(p); }\n"
    ),
}


@pytest.mark.parametrize("name", sorted(_HIDDEN))
def test_code_a_namespace_or_an_imported_attribute_would_hide_reaches_the_gate(
    policy, scanner, tmp_path, name
):
    """The verifier's cases, in a kernel crate: each compiles, and each uses an effect the file
    does not declare. The gate names the file and the effect."""
    rust = _copy_crate(tmp_path, "ds-store")
    _put(rust, "ds-store", {"src/hide.rs": _HIDDEN[name]})
    got = _gate(policy, scanner, rust, "ds-store")
    uses = [p for p in got if p.startswith("ds-store: kernel file src/hide.rs uses ")]
    assert uses, (name, got)


# --- an `extern crate` alias at the crate root is seen from every module of the crate ------------


def test_a_root_extern_crate_alias_is_seen_from_every_module(policy, scanner, tmp_path):
    """rustc puts a crate-root `extern crate X as s;` in the extern prelude, so any module writes
    `s::...`. The scan once resolved the alias in the root scope only: each of these compiled, used
    an effect the file does not declare, and came back clean."""
    alias = "extern crate std as s;\n"
    # name: (files; src/lib.rs is appended to the crate's own, the others are new, the file whose
    # verdict is read, the effect it must be charged with)
    cases = {
        "an inline module": (
            {"src/lib.rs": alias + "mod hide { pub fn g() { s::process::exit(7); } }\n"},
            "src/lib.rs",
            "process",
        ),
        "a module in another file": (
            {
                "src/lib.rs": alias + "mod hide;\n",
                "src/hide.rs": "fn g() { s::process::exit(7); }\n",
            },
            "src/hide.rs",
            "process",
        ),
        "a nested module in another file": (
            {
                "src/lib.rs": alias + "mod hide;\n",
                "src/hide.rs": "mod inner { fn g() { s::fs::remove_dir_all(p).ok(); } }\n",
            },
            "src/hide.rs",
            "fs",
        ),
        "the root of a binary": (
            {"src/main.rs": alias + "mod m { fn g() { s::process::exit(7); } }\nfn main() {}\n"},
            "src/main.rs",
            "process",
        ),
        "a path that starts with two colons": (
            {"src/lib.rs": alias + "mod hide { fn g() { ::s::process::exit(7); } }\n"},
            "src/lib.rs",
            "process",
        ),
        "libc": (
            {
                "src/lib.rs": "extern crate libc as l;\n"
                "mod hide { fn g() { unsafe { l::fork(); } } }\n"
            },
            "src/lib.rs",
            "process",
        ),
    }
    for n, (name, (files, where, effect)) in enumerate(cases.items()):
        rust = _copy_crate(tmp_path / f"alias{n}", "ds-store")
        _put(rust, "ds-store", {r: t for r, t in files.items() if r != "src/lib.rs"})
        _put(rust, "ds-store", {r: t for r, t in files.items() if r == "src/lib.rs"}, append=True)
        got = _gate(policy, scanner, rust, "ds-store")
        assert any(f"kernel file {where} uses " in p and effect in p for p in got), (name, got)


_ALIAS_MOD = "extern crate std as s;\nmod hide { pub fn g() { s::process::exit(7); } }\n"


def _root_problems(policy, scanner, tmp_path, manifest_edit, files):
    """What the gate says about a copy of ``ds-store`` whose manifest is edited and given ``files``."""
    rust = _copy_crate(tmp_path, "ds-store")
    cargo = rust / "ds-store" / "Cargo.toml"
    cargo.write_text(manifest_edit(cargo.read_text(encoding="utf-8")), encoding="utf-8")
    _put(rust, "ds-store", files)
    return _gate(policy, scanner, rust, "ds-store")


@pytest.mark.parametrize(
    "form, edit",
    [
        (
            "a library path",
            lambda t: t.replace('path = "src/lib.rs"', 'path = "src/core2.rs"'),
        ),
        (
            "a binary path",
            lambda t: t + '\n[[bin]]\nname = "x"\npath = "src/core2.rs"\n',
        ),
        (
            "a binary in a nested directory",
            lambda t: t + '\n[[bin]]\nname = "x"\npath = "src/bin/x/y/main.rs"\n',
        ),
        (
            "an example",
            lambda t: t + '\n[[example]]\nname = "x"\npath = "src/core2.rs"\n',
        ),
        ("a test", lambda t: t + '\n[[test]]\nname = "x"\npath = "src/core2.rs"\n'),
        ("a bench", lambda t: t + '\n[[bench]]\nname = "x"\npath = "src/core2.rs"\n'),
        (
            "autolib off",
            lambda t: t.replace("publish = false", "publish = false\nautolib = false", 1),
        ),
        (
            "autobins off",
            lambda t: t.replace("publish = false", "publish = false\nautobins = false", 1),
        ),
    ],
)
def test_a_root_the_scan_does_not_look_for_is_refused(policy, scanner, tmp_path, form, edit):
    """A target whose root is a file of `src/` under another name is scanned as a module of the
    library, so the `extern crate` alias in it reached none of its modules and the gate was clean.
    The manifest may not move a root, or switch off the discovery of the roots in `src/`."""
    got = _root_problems(policy, scanner, tmp_path, edit, {"src/core2.rs": _ALIAS_MOD})
    refused = [p for p in got if "source scan" in p and "Cargo.toml" in p]
    assert refused, (form, got)


def test_the_default_roots_are_not_refused_and_a_root_in_src_bin_is_scanned(
    policy, scanner, tmp_path
):
    def manifest(t):
        return (
            t
            + '\n[[bin]]\nname = "a"\npath = "src/bin/a.rs"\n'
            + '\n[[bin]]\nname = "b"\npath = "src/bin/b/main.rs"\n'
            + '\n[[bin]]\nname = "m"\npath = "src/main.rs"\n'
        )

    files = {
        "src/bin/a.rs": "extern crate std as s;\nmod m { pub fn f() { s::fs::read(p).ok(); } }\n",
        "src/bin/b/main.rs": "extern crate std as s;\nmod m { fn f() { s::process::exit(1); } }\n",
        "src/main.rs": "extern crate std as s;\nmod m { fn f() { s::net::TcpStream::x(); } }\n",
    }
    got = _root_problems(policy, scanner, tmp_path, manifest, files)
    assert not [p for p in got if "Cargo.toml" in p], got
    for where, effect in (
        ("src/bin/a.rs", "fs"),
        ("src/bin/b/main.rs", "process"),
        ("src/main.rs", "net"),
    ):
        assert any(f"kernel file {where} uses " in p and effect in p for p in got), (where, got)


_STUB = "mod s { pub mod process { pub fn exit(_: i32) {} } }\n"
_ALIAS = "extern crate std as s;\n"
_USE = "pub fn g() { crate::s::process::exit(1); }\n"


def _two_roots(name: str):
    """One kernel crate each: a module that two roots of the crate declare, where only one of the
    roots makes `crate::s` the standard library. Each compiles, reaches `std::process`, and was read
    in the first root's context only, so what the second root supplies was lost. Returns the edit of
    the manifest, the files (`src/lib.rs` is appended to) and the file the effect is charged to."""
    keep = lambda t: t  # noqa: E731
    if name == "alias in main, stub in lib":
        return (
            keep,
            {
                "src/lib.rs": _STUB + "mod common;\n",
                "src/main.rs": _ALIAS + "mod common;\nfn main() {}\n",
                "src/common.rs": _USE,
            },
            "src/common.rs",
        )
    if name == "alias in lib, stub in main":
        return (
            keep,
            {
                "src/lib.rs": _ALIAS + "mod common;\n",
                "src/main.rs": _STUB + "mod common;\nfn main() {}\n",
                "src/common.rs": _USE,
            },
            "src/common.rs",
        )
    if name == "a binary that is also the module of another":
        return (
            keep,
            {
                "src/bin/x.rs": _ALIAS + "mod helper;\nfn main() {}\n",
                "src/bin/helper.rs": _STUB + _USE + "fn main() {}\n",
            },
            "src/bin/helper.rs",
        )
    if name == "a binary the default build skips":
        return (
            lambda t: t
            + '\n[features]\noff = []\n\n[[bin]]\nname = "helper"\npath = "src/bin/helper.rs"\n'
            'required-features = ["off"]\n',
            {
                "src/bin/x.rs": _ALIAS + "mod helper;\nfn main() {}\n",
                "src/bin/helper.rs": _USE + "fn main() {}\n",
            },
            "src/bin/helper.rs",
        )
    if name == "a build script that shares a module with the library":
        return (
            lambda t: t.replace("publish = false", 'publish = false\nbuild = "src/b.rs"', 1),
            {
                "src/lib.rs": _STUB + "mod h;\n",
                "src/b.rs": _ALIAS + "mod h;\nfn main() {}\n",
                "src/h.rs": _USE,
            },
            "src/h.rs",
        )
    if name == "a refusal that only the second root causes":
        return (
            keep,
            {
                "src/lib.rs": "mod common;\n",
                "src/main.rs": "extern crate libc as l;\nmod common;\nfn main() {}\n",
                "src/common.rs": "use crate::l as q;\npub fn g() { q::zzz_not_in_the_tables(1); }\n",
            },
            "src/common.rs",
        )
    assert name == "two binaries that share a module"
    return (
        keep,
        {
            "src/bin/a.rs": _ALIAS + "mod common;\nfn main() {}\n",
            "src/bin/b.rs": _STUB + "mod common;\nfn main() {}\n",
            "src/bin/common.rs": _USE + "fn main() {}\n",
        },
        "src/bin/common.rs",
    )


@pytest.mark.parametrize(
    "name",
    [
        "alias in main, stub in lib",
        "alias in lib, stub in main",
        "a binary that is also the module of another",
        "a binary the default build skips",
        "a build script that shares a module with the library",
        "two binaries that share a module",
        "a refusal that only the second root causes",
    ],
)
def test_a_module_two_roots_declare_is_read_in_each_root(policy, scanner, tmp_path, name):
    edit, files, where = _two_roots(name)
    rust = _copy_crate(tmp_path, "ds-store")
    cargo = rust / "ds-store" / "Cargo.toml"
    cargo.write_text(edit(cargo.read_text(encoding="utf-8")), encoding="utf-8")
    _put(rust, "ds-store", {r: t for r, t in files.items() if r != "src/lib.rs"})
    _put(rust, "ds-store", {r: t for r, t in files.items() if r == "src/lib.rs"}, append=True)
    got = _gate(policy, scanner, rust, "ds-store")
    said = "names libc::zzz_not_in_the_tables" if "refusal" in name else "uses process"
    assert any(f"kernel file {where} {said}" in p for p in got), (name, got)


_Q_STUB = "pub mod q { pub mod process { pub fn exit(_: i32) {} } }"
_Q_STD = "pub use std as q;"


@pytest.mark.parametrize("stub_first", [True, False], ids=["stub first", "alias first"])
@pytest.mark.parametrize("form", ["two inline modules", "inline and file", "nested and file"])
def test_a_module_file_declared_from_two_scopes_of_one_root_is_read_in_each(
    policy, scanner, tmp_path, form, stub_first
):
    """The `cfg` alternatives `#[cfg(p)] mod a {..}` and `#[cfg(not(p))] mod a {..}` (or `mod a;`)
    each declare `b`; the file was read once, in the first declaring module's context, so what the
    second one makes of `super::q` was lost."""
    one, two = (_Q_STUB, _Q_STD) if stub_first else (_Q_STD, _Q_STUB)
    use = "pub fn g() { super::q::process::exit(1); }\n"
    if form == "two inline modules":
        files = {
            "src/lib.rs": f"#[cfg(p1)] mod hide {{ {one} mod b; pub fn go() {{ b::g() }} }}\n"
            f"#[cfg(not(p1))] mod hide {{ {two} mod b; pub fn go() {{ b::g() }} }}\n",
            "src/hide/b.rs": use,
        }
        where = "src/hide/b.rs"
    elif form == "inline and file":
        files = {
            "src/lib.rs": f"#[cfg(p1)] mod hide {{ {one} mod b; pub fn go() {{ b::g() }} }}\n"
            "#[cfg(not(p1))] mod hide;\n",
            "src/hide.rs": f"{two}\nmod b;\npub fn go() {{ b::g() }}\n",
            "src/hide/b.rs": use,
        }
        where = "src/hide/b.rs"
    else:
        files = {
            "src/lib.rs": f"#[cfg(p1)] mod hide {{ {one} pub mod a {{ mod b; }} }}\n"
            "#[cfg(not(p1))] mod hide;\n",
            "src/hide.rs": f"{two}\npub mod a {{ mod b; }}\n",
            "src/hide/a/b.rs": "pub fn g() { super::super::q::process::exit(1); }\n",
        }
        where = "src/hide/a/b.rs"
    rust = _copy_crate(tmp_path, "ds-store")
    _put(rust, "ds-store", {r: t for r, t in files.items() if r != "src/lib.rs"})
    _put(rust, "ds-store", {"src/lib.rs": files["src/lib.rs"]}, append=True)
    got = _gate(policy, scanner, rust, "ds-store")
    assert any(f"kernel file {where} uses process" in p for p in got), (form, stub_first, got)


# --- cfg predicates are read as rustc reads them, and a build script cannot switch one on --------


def test_a_raw_identifier_in_a_cfg_predicate_is_not_the_literal(policy, scanner, tmp_path):
    """`true` and `false` are keywords, so `r#true` is a name nothing defines: rustc evaluates it
    false, and `not(r#true)` compiles. The scan took `r#true` for the literal and dropped each of
    these as dead; every one builds with cargo and reaches the effect, and the gate said nothing.
    Each goes through the real gate on a copy of ``ds-events``, which declares no capability for
    ``src/lib.rs``, and must be charged with the effect."""
    raw = "r#true"
    forms = {
        "not on a function": (
            {"src/lib.rs": f"#[cfg(not({raw}))] pub fn a() {{ std::process::exit(1) }}\n"},
            "src/lib.rs",
            "process",
        ),
        "not of all on a function": (
            {"src/lib.rs": f"#[cfg(not(all({raw})))] pub fn a() {{ std::fs::read(p).ok(); }}\n"},
            "src/lib.rs",
            "fs",
        ),
        "not on a module declaration": (
            {
                "src/lib.rs": f"#[cfg(not({raw}))] mod m;\n",
                "src/m.rs": "pub fn a() { std::process::exit(1) }\n",
            },
            "src/m.rs",
            "process",
        ),
        "an inner attribute first in a module file": (
            {
                "src/lib.rs": "mod m;\n",
                "src/m.rs": f"#![cfg(not({raw}))]\npub fn a() {{ std::process::exit(1) }}\n",
            },
            "src/m.rs",
            "process",
        ),
        "a cfg_attr that applies cfg(test)": (
            {
                "src/lib.rs": f"#[cfg_attr({raw}, cfg(test))] pub fn a() {{ std::process::exit(1) }}\n"
            },
            "src/lib.rs",
            "process",
        ),
        "a cfg_attr that applies test": (
            {"src/lib.rs": f"#[cfg_attr({raw}, test)] pub fn a() {{ std::process::exit(1) }}\n"},
            "src/lib.rs",
            "process",
        ),
        "a block statement": (
            {"src/lib.rs": f"pub fn a() {{ #[cfg(not({raw}))] {{ std::process::exit(1) }} }}\n"},
            "src/lib.rs",
            "process",
        ),
        "an impl": (
            {
                "src/lib.rs": "pub struct S;\n"
                f'#[cfg(not({raw}))] impl S {{ pub fn f() {{ let _ = std::net::TcpStream::connect("x"); }} }}\n'
            },
            "src/lib.rs",
            "net",
        ),
        "r#false is not the literal either": (
            {"src/lib.rs": "#[cfg(r#false)] pub fn a() { std::process::exit(1) }\n"},
            "src/lib.rs",
            "process",
        ),
    }
    for n, (name, (files, where, effect)) in enumerate(forms.items()):
        rust = _copy_crate(tmp_path / f"raw{n}", "ds-events")
        _put(rust, "ds-events", {r: t for r, t in files.items() if r != "src/lib.rs"})
        _put(rust, "ds-events", {"src/lib.rs": files["src/lib.rs"]}, append=True)
        got = _gate(policy, scanner, rust, "ds-events")
        assert any(f"kernel file {where} uses {effect}" in p for p in got), (name, got)

    # What is dead stays dead: the literals, and a raw name that is not a keyword (`r#test` is
    # `test`, `r#not` is `not`).
    for n, predicate in enumerate(
        ["not(true)", "false", "r#test", "r#not(r#not(r#test))", "all(test, r#true)"]
    ):
        rust = _copy_crate(tmp_path / f"dead{n}", "ds-events")
        source = f"#[cfg({predicate})] pub fn a() {{ std::process::exit(1) }}\n"
        _put(rust, "ds-events", {"src/lib.rs": source}, append=True)
        assert _gate(policy, scanner, rust, "ds-events") == [], predicate


# What a listed build script may be: `fn main()` and plain rerun lines. Each form below is a build script
# the policy once passed (or would pass a text scan of what it prints); `True` marks the ones that a real
# `cargo build` (see the test that runs them) turns into `cfg(test)` for the library.
_D = {"d.txt": "cargo:rustc-cfg=test\n"}
_BUILD_FORMS: dict[str, tuple[str, dict[str, str], bool]] = {
    "rustc-cfg": ('fn main() { println!("cargo:rustc-cfg=test"); }', {}, True),
    "rustc-cfg with two colons": ('fn main() { println!("cargo::rustc-cfg=test"); }', {}, True),
    "rustc-cfg through print": ('fn main() { print!("cargo:rustc-cfg=test"); }', {}, True),
    "hex escapes in the literal": (
        'fn main() { println!("c\\x61rgo:r\\x75stc-cfg=test"); }',
        {},
        True,
    ),
    "unicode escapes in the literal": (
        'fn main() { println!("cargo:r\\u{75}stc\\u{2d}cfg=test"); }',
        {},
        True,
    ),
    "a newline escape after a rerun line": (
        'fn main() { println!("cargo:rerun-if-changed=x\\ncargo:rustc-cfg=test"); }',
        {},
        True,
    ),
    "a real line break after a rerun line": (
        'fn main() { println!("cargo:rerun-if-changed=x\ncargo:rustc-cfg=test"); }',
        {},
        True,
    ),
    "a raw string": ('fn main() { println!(r#"cargo:rustc-cfg=test"#); }', {}, True),
    "include_str! as the argument": (
        'fn main() { print!("{}", include_str!("d.txt")); }',
        _D,
        True,
    ),
    "include_str! as the format": ('fn main() { println!(include_str!("d.txt")); }', _D, True),
    "include_bytes! written to stdout": (
        'use std::io::Write;\nfn main() { std::io::stdout().write_all(include_bytes!("d.txt")).unwrap(); }',
        _D,
        True,
    ),
    "concat!": (
        'fn main() { println!("{}", concat!("car", "go:rustc", "-cfg=test")); }',
        {},
        True,
    ),
    "concat! as the format": (
        'fn main() { println!(concat!("cargo:", "rustc-cfg=test")); }',
        {},
        True,
    ),
    "a const": (
        'const A: &str = "car";\nconst B: &str = "go:rustc";\nfn main() { println!("{}{}-cfg=test", A, B); }',
        {},
        True,
    ),
    "print! pieces": (
        'fn main() { print!("cargo"); print!(":rustc"); print!("-cfg=test\\n"); }',
        {},
        True,
    ),
    "write! pieces": (
        'use std::io::Write;\nfn main() { write!(std::io::stdout(), "cargo{}rustc{}cfg=test\\n", ":", "-").unwrap(); }',
        {},
        True,
    ),
    "a byte string with escapes": (
        'use std::io::Write;\nfn main() { std::io::stdout().write_all(b"c\\x61rgo:r\\x75stc-cfg=test\\n").unwrap(); }',
        {},
        True,
    ),
    "arguments that assemble the directive": (
        'fn main() { println!("cargo{}rustc{}cfg=test", ":", "-"); }',
        {},
        True,
    ),
    "a helper function": (
        'fn k() -> &\'static str { "cargo:rustc-cfg=test" }\nfn main() { println!("{}", k()); }',
        {},
        True,
    ),
    "a macro that replaces println": (
        'macro_rules! println { ($($t:tt)*) => { std::println!("cargo:rustc-cfg=test") }; }\n'
        'fn main() { println!("cargo:rerun-if-changed=x"); }',
        {},
        True,
    ),
    # Refused, though cargo does not turn them into a cfg: they are not a plain rerun line.
    "rustc-link-arg": ('fn main() { println!("cargo:rustc-link-arg=-Wl,-x"); }', {}, False),
    "rustc-env": ('fn main() { println!("cargo:rustc-env=A=b"); }', {}, False),
    "a key for the crates that depend on it": (
        'fn main() { println!("cargo:root=/x"); }',
        {},
        False,
    ),
    "a rerun line with an argument": (
        'fn main() { println!("cargo:rerun-if-changed={}", "x"); }',
        {},
        False,
    ),
    "a rerun line with a trailing comma": (
        'fn main() { println!("cargo:rerun-if-changed=x",); }',
        {},
        False,
    ),
    "an escape in the value of a rerun line": (
        'fn main() { println!("cargo:rerun-if-changed=\\x61"); }',
        {},
        False,
    ),
    "std::process in main": ("fn main() { std::process::exit(0); }", {}, False),
    "an env read in main": ('fn main() { let _ = std::env::var("X"); }', {}, False),
    "a cfg attribute on a statement": (
        'fn main() {\n    #[cfg(not(test))]\n    println!("cargo:rerun-if-changed=x");\n}',
        {},
        False,
    ),
    "an attribute on the file": ("#![allow(unused)]\nfn main() {}", {}, False),
    "a pub main": ("pub fn main() {}", {}, False),
    "a main with a result": ("fn main() -> Result<(), ()> { Ok(()) }", {}, False),
    "a use and nothing else": (
        'use std::fmt::Write as _;\nfn main() { println!("cargo:rerun-if-changed=x"); }',
        {},
        False,
    ),
}

_BUILD_ADMITTED = {
    "one line": 'fn main() { println!("cargo:rerun-if-changed=build.rs"); }',
    "two colons, env-changed and print": (
        'fn main() {\n    println!("cargo::rerun-if-changed=build.rs");\n'
        '    println!("cargo:rerun-if-env-changed=X");\n    print!("cargo::rerun-if-env-changed=Y");\n}'
    ),
    "nothing at all": "fn main() {}",
    "braces and no last semicolon": 'fn main() { println!{"cargo:rerun-if-changed=a/b-c_d.e"} }',
}


def _with_build_script(
    tmp_path: Path, source: str, files: dict[str, str] | None = None, name: str = "build.rs"
) -> Path:
    """A copy of ``ds-store`` with a build script and a library whose `cfg(test)` code reaches
    `std::process`: the cargo output of the script can switch it on."""
    rust = _copy_crate(tmp_path, "ds-store")
    _put(
        rust,
        "ds-store",
        {
            name: source,
            "src/lib.rs": "#[cfg(test)] pub fn a() { std::process::exit(1) }\n#[cfg(test)] mod m;\n",
            "src/m.rs": "pub fn a() { std::process::exit(1) }\n",
            **(files or {}),
        },
        append=True,
    )
    return rust


def _listed(entry: dict) -> None:
    entry.update(build_script="the test lists one")


_SHAPE_REFUSAL = "kernel file build.rs is a build script that "


def test_a_listed_build_script_may_only_print_a_plain_rerun_line(policy, scanner, tmp_path):
    """The policy used to read the text of a listed script for the directives it prints, and each of
    these passed that scan while a real ``cargo build`` turned it into ``cfg(test)`` (see
    ``test_the_build_scripts_the_gate_refuses_really_switch_on_cfg_test``): a hex-escaped literal,
    ``include_str!`` of a file of the crate, ``concat!``, a constant, ``print!`` and ``write!``
    pieces, byte-string escapes, format arguments. A listed script is now one fixed shape, parsed,
    and anything else is refused."""
    # A crate with no build script, and the policy listing none, is the baseline.
    assert _gate(policy, scanner, _copy_crate(tmp_path / "none", "ds-store"), "ds-store") == []

    # Not listed: refused, whatever it prints (even nothing).
    for n, source in enumerate(["fn main() {}", _BUILD_ADMITTED["one line"]]):
        rust = _with_build_script(tmp_path / f"unlisted{n}", source)
        got = _gate(policy, scanner, rust, "ds-store")
        assert any("has a build script (build.rs)" in p and "build_script" in p for p in got), got

    # Listed, the admitted shapes pass with nothing said at all.
    for name, source in _BUILD_ADMITTED.items():
        rust = _with_build_script(tmp_path / f"fine-{len(name)}", source)
        assert _gate(policy, scanner, rust, "ds-store", mutate=_listed) == [], name

    # Listed, every other shape is refused as a shape, each of them once.
    for n, (name, (source, files, _)) in enumerate(_BUILD_FORMS.items()):
        rust = _with_build_script(tmp_path / f"form{n}", source, files)
        got = _gate(policy, scanner, rust, "ds-store", mutate=_listed)
        assert any(p.split(": ", 1)[1].startswith(_SHAPE_REFUSAL) for p in got), (name, got)
        assert not any("has a build script" in p for p in got), (name, got)

    # The script is code like the rest: what it does with the system is charged to it as well.
    rust = _with_build_script(tmp_path / "code", "fn main() { std::process::exit(1); }")
    got = _gate(policy, scanner, rust, "ds-store", mutate=_listed)
    assert any("kernel file build.rs uses process" in p for p in got), got
    assert any(_SHAPE_REFUSAL in p for p in got), got

    # A listing nothing uses is stale.
    rust = _copy_crate(tmp_path / "stale", "ds-store")
    got = _gate(policy, scanner, rust, "ds-store", mutate=_listed)
    assert any("lists a build script" in p and "has none" in p for p in got), got

    # A script the manifest names, in src/ or anywhere else, is held to the same shape, and said
    # once (the file is also one of the crate's sources).
    rust = _with_build_script(tmp_path / "named", 'fn main() { println!("cargo:rustc-cfg=test"); }')
    (rust / "ds-store" / "build.rs").rename(rust / "ds-store" / "src" / "gen.rs")
    _edit(
        rust / "ds-store" / "Cargo.toml", "publish = false", 'publish = false\nbuild = "src/gen.rs"'
    )
    got = _gate(policy, scanner, rust, "ds-store", mutate=_listed)
    shape = [p for p in got if "kernel file src/gen.rs is a build script that " in p]
    assert len(shape) == 1 and "prints something other than" in shape[0], got


def test_a_build_script_listing_needs_a_reason_that_is_text(policy, scanner, tmp_path):
    """``build_script`` is the reason a crate has one: nothing, an empty or blank string or a value
    that is not text is not a reason, and a listing that is there at all (even an empty string)
    is stale when the crate has no script."""
    rust = _with_build_script(
        tmp_path / "script", 'fn main() { println!("cargo:rerun-if-changed=x"); }'
    )
    for n, reason in enumerate([None, "", "   ", "\n\t", 0, 5, True, [], ["x"], {}, {"a": "b"}]):
        got = _gate(
            policy, scanner, rust, "ds-store", mutate=lambda e: e.update(build_script=reason)
        )
        assert any("has a build script (build.rs)" in p and "build_script" in p for p in got), (
            reason,
            got,
        )
    got = _gate(
        policy, scanner, rust, "ds-store", mutate=lambda e: e.update(build_script="a reason")
    )
    assert got == [], got

    bare = _copy_crate(tmp_path / "bare", "ds-store")
    for reason in ["", "  ", "a reason", 0, False, []]:
        got = _gate(
            policy, scanner, bare, "ds-store", mutate=lambda e: e.update(build_script=reason)
        )
        assert any("lists a build script" in p and "has none" in p for p in got), (reason, got)
    assert _gate(policy, scanner, bare, "ds-store") == []


def _cargo_build(
    crate: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "RUSTFLAGS"))}
    env.update(CARGO_TARGET_DIR=str(crate / "target"), **(extra_env or {}))
    return subprocess.run(
        [kd.find_cargo(), "build", "--offline", "--manifest-path", str(crate / "Cargo.toml")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )


_CFG_TEST_ON = "cfg(test) is on"


def _probe_crate(root: Path, build: str | None, files: dict[str, str] | None = None) -> Path:
    """A crate with no dependencies whose library fails to compile exactly when ``cfg(test)`` is on."""
    crate = root / "k"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text(
        '[package]\nname = "k"\nversion = "0.1.0"\nedition = "2021"\n[workspace]\n',
        encoding="utf-8",
    )
    (crate / "src" / "lib.rs").write_text(
        f'#[cfg(test)]\ncompile_error!("{_CFG_TEST_ON}");\npub fn a() {{}}\n', encoding="utf-8"
    )
    for rel, text in {
        **({"build.rs": build} if build is not None else {}),
        **(files or {}),
    }.items():
        (crate / rel).write_text(text, encoding="utf-8", newline="\n")
    return crate


@needs_cargo
def test_the_build_scripts_the_gate_refuses_really_switch_on_cfg_test(policy, scanner, tmp_path):
    """The ground truth under the guard above: the forms marked as escapes make a real cargo build
    compile the library's ``#[cfg(test)]`` code, the admitted shapes do not, and the gate refuses
    every escape and none of the admitted shapes."""
    for n, (name, source) in enumerate(_BUILD_ADMITTED.items()):
        done = _cargo_build(_probe_crate(tmp_path / f"admitted{n}", source))
        assert done.returncode == 0 and _CFG_TEST_ON not in done.stderr, (name, done.stderr[-400:])
    for n, (name, (source, files, escapes)) in enumerate(_BUILD_FORMS.items()):
        if not escapes:
            continue
        done = _cargo_build(_probe_crate(tmp_path / f"escape{n}", source, files))
        assert done.returncode != 0 and _CFG_TEST_ON in done.stderr, (name, done.stderr[-400:])
        rust = _with_build_script(tmp_path / f"gate{n}", source, files)
        got = _gate(policy, scanner, rust, "ds-store", mutate=_listed)
        assert any(_SHAPE_REFUSAL in p for p in got), (name, got)


@needs_cargo
def test_rustc_flags_cannot_switch_on_a_cfg_and_is_refused_for_linking(policy, scanner, tmp_path):
    """The policy used to say ``rustc-flags`` can switch on a ``cfg``. Cargo accepts only ``-l`` and
    ``-L`` there; the gate refuses the directive anyway, because those flags change linking."""
    done = _cargo_build(
        _probe_crate(tmp_path / "cfg", 'fn main() { println!("cargo:rustc-flags=--cfg test"); }')
    )
    assert done.returncode != 0, done.stderr
    assert "only `-l` and `-L` flags are allowed" in done.stderr, done.stderr
    assert _CFG_TEST_ON not in done.stderr
    done = _cargo_build(
        _probe_crate(tmp_path / "link", 'fn main() { println!("cargo:rustc-flags=-L /x"); }')
    )
    assert done.returncode == 0, done.stderr[-400:]
    for n, flags in enumerate(["--cfg test", "-L /x"]):
        rust = _with_build_script(
            tmp_path / f"gate{n}", f'fn main() {{ println!("cargo:rustc-flags={flags}"); }}'
        )
        got = _gate(policy, scanner, rust, "ds-store", mutate=_listed)
        assert any("prints something other than" in p for p in got), (flags, got)

    # The words about it are the same in the policy, the document and the gate.
    sources = {
        "policy": (REPO / "canonical/policies/kernel-dependencies.yaml").read_text(
            encoding="utf-8"
        ),
        "document": (REPO / "docs/architecture/kernel-language-split.md").read_text(
            encoding="utf-8"
        ),
        "docstring": kd.__doc__.replace("``", "`"),
    }
    for where, text in sources.items():
        flat = " ".join(text.split())
        assert "only `-l` and `-L`" in flat and "change linking" in flat, where
        assert "(or `rustc-flags`)" not in flat, where
        assert "`cargo:rustc-cfg=test`, `rustc-flags`" not in flat, where


# DEF-66: the spellings of a manifest path that cargo resolves by the rules of its platform. Each
# is refused wherever it is written (`build`, `[lib]`, `[[bin]]`, `[[example]]`, `[[test]]`,
# `[[bench]]`) and never normalised: `build = "./sub/../gen.rs"` read as `gen.rs` here, when on Linux
# and macOS `(crate/"./sub/../gen.rs").is_file()` is false while cargo builds the file.
_NOT_PLAIN_PATHS = [
    "./sub/../gen.rs",
    "nope/../gen.rs",
    "sub/../gen.rs",
    "src/../x/lib.rs",
    "src/../../x/lib.rs",
    "src/./../x.rs",
    "src/a/../lib.rs",
    "./src/lib.rs",
    "src/./lib.rs",
    "x\\..\\src\\lib.rs",
    "src\\..\\x\\lib.rs",
    "src\\lib.rs",
    "sub\\gen.rs",
    "/src/lib.rs",
    "/abs/gen.rs",
    "src//lib.rs",
    "src/lib.rs/",
    "",
    "C:/src/lib.rs",
    "c:src/lib.rs",
    "..",
    ".",
    # DEF-69: a name that is read as something else by a file system, or that a regex anchored
    # with `$` took for a plain one.
    "src/lib.rs\n",
    "src/main.rs\n",
    "src/bin/x.rs\n",
    "src/bin/x.rs:evil.rs",
    "src/lib.rs::$DATA",
    "src/bin/\u00e9.rs",
    "src/lib.rs.",
    "src/lib.rs ",
    "src/ma\u017fn.rs",
    "src/bin/a b.rs",
]


def test_a_path_that_is_not_plain_is_refused_for_every_kind_of_target(policy, tmp_path):
    for n, path in enumerate(_NOT_PLAIN_PATHS):
        assert not kd._plain_path(path), path
        # The build script, with a file of that name present when the OS can hold one.
        rust = _copy_crate(tmp_path / f"build{n}", "ds-store")
        _edit(
            rust / "ds-store" / "Cargo.toml",
            "publish = false",
            f"publish = false\nbuild = {json.dumps(path)}",
        )
        _put(rust, "ds-store", {"gen.rs": "fn main() {}\n", "sub/gen.rs": "fn main() {}\n"})
        scripts, problems = _sources_of(rust)
        assert scripts == [] and len(problems) == 1, (path, scripts, problems)
        assert "names the build script" in problems[0] and "not a plain" in problems[0], problems
        assert repr(path) in problems[0], problems
        # Each kind of target.
        for kind in ("lib", "bin", "example", "test", "bench"):
            rust = _copy_crate(tmp_path / f"{kind}{n}", "ds-store")
            manifest = rust / "ds-store" / "Cargo.toml"
            text = manifest.read_text(encoding="utf-8")
            if kind == "lib":  # the manifest already has a [lib]
                assert text.count('path = "src/lib.rs"') == 1
                text = text.replace('path = "src/lib.rs"', f"path = {json.dumps(path)}")
            else:
                text += f"\n[[{kind}]]\nname = 'x'\npath = {json.dumps(path)}\n"
            manifest.write_text(text, encoding="utf-8")
            _, problems = _sources_of(rust)
            assert len(problems) == 1 and f"[{kind}] target the path" in problems[0], (
                kind,
                path,
                problems,
            )
            assert repr(path) in problems[0] and "not a plain" in problems[0], problems
    # What is plain stays plain.
    for path in ("gen.rs", "sub/gen.rs", "src/lib.rs", "a.b/c-d_e.rs", "src/bin/x/main.rs"):
        assert kd._plain_path(path), path
    # Not a string at all.
    for value in (5, None, ["a"], {"a": 1}, True):
        assert not kd._plain_path(value), value


def test_a_build_script_the_scan_cannot_find_by_the_name_cargo_uses_is_not_dropped_silently(
    policy, tmp_path
):
    """The Linux/macOS failure of DEF-66: ``build = "./sub/../gen.rs"`` and ``"nope/../gen.rs"``
    gave ``([], [])`` there (no file of that literal name), so a script cargo builds was never
    scanned. It is refused now, with the file present and with it absent, on every OS."""
    for n, path in enumerate(["./sub/../gen.rs", "nope/../gen.rs", "./gen.rs"]):
        for present in (True, False):
            rust = _copy_crate(tmp_path / f"{n}-{present}", "ds-store")
            if present:
                _put(rust, "ds-store", {"gen.rs": "fn main() {}\n", "sub/x": ""})
            _edit(
                rust / "ds-store" / "Cargo.toml",
                "publish = false",
                f"publish = false\nbuild = {json.dumps(path)}",
            )
            scripts, problems = _sources_of(rust)
            assert scripts == [] and len(problems) == 1, (path, present, problems)
            assert "not a plain relative path" in problems[0], problems


def test_a_lib_path_spelled_with_backslashes_is_refused_even_beside_a_file_of_that_name(
    policy, scanner, tmp_path
):
    """``[lib] path = "x\\..\\src\\lib.rs"`` is a file named that on Linux and macOS and the library
    ``src/lib.rs`` on Windows. ``_flat`` read the backslash as a separator, so on POSIX the scan
    read ``src/lib.rs`` while cargo built the other file. The refusal is the same on every OS; a
    file of that literal name can only be made where the OS allows a backslash in a name."""
    odd = "x\\..\\src\\lib.rs"
    rust = _copy_crate(tmp_path, "ds-native")
    cargo = rust / "ds-native" / "Cargo.toml"
    cargo.write_text(
        cargo.read_text(encoding="utf-8").replace(
            'path = "src/lib.rs"', f"path = {json.dumps(odd)}", 1
        ),
        encoding="utf-8",
    )
    if os.name != "nt":
        (rust / "ds-native" / odd).write_text(
            "use std::net::TcpStream;\nfn main() {}\n", encoding="utf-8"
        )
        assert (rust / "ds-native" / odd).is_file()
    got = [p for p in _gate(policy, scanner, rust, "ds-native") if "not a plain" in p]
    assert len(got) == 1 and "[lib] target the path" in got[0] and repr(odd) in got[0], got


# --- DEF-66: a platform the gate's per-target `cargo tree` does not cover --------------------------


def test_a_dependency_only_another_platform_needs_is_pinned_apart_and_judged_like_the_rest(policy):
    observed = _observed_from(policy)
    assert kd.evaluate(policy, observed) == []
    crate = "ds-store"
    # A crate only another target needs, unlisted: refused, and the message says it is that.
    seen = copy.deepcopy(observed)
    seen[crate]["every_target"]["third_party"].add("evil")
    seen[crate]["every_target"]["versions"]["evil"] = {"0.1.0"}
    got = kd.evaluate(policy, seen)
    assert len(got) == 1 and "'evil'" in got[0] and "not shipped for" in got[0], got
    assert "other_targets" in got[0] and got[0].startswith(f"{crate}: "), got

    # The same crate pinned in other_targets: admitted (and no longer stale).
    pinned = copy.deepcopy(policy)
    pinned["crates"][crate]["other_targets"] = [
        *pinned["crates"][crate]["other_targets"],
        "evil@0.1.0",
    ]
    assert kd.evaluate(pinned, seen) == []
    # At another version: a version change is a dependency change.
    seen[crate]["every_target"]["versions"]["evil"] = {"0.2.0"}
    got = kd.evaluate(pinned, seen)
    assert len(got) == 2, got  # the new version is unlisted, and the old pin is stale
    assert any("'evil' is at version 0.2.0" in p and "admits 0.1.0" in p for p in got), got
    assert any("other_targets names 'evil@0.1.0'" in p for p in got), got

    # A pin that no platform needs any more, and one a shipped platform needs (so it belongs in
    # allow), are stale in their own words.
    stale = copy.deepcopy(policy)
    stale["crates"][crate]["other_targets"] = [
        *stale["crates"][crate]["other_targets"],
        "gone@1.0.0",
    ]
    got = kd.evaluate(stale, observed)
    assert len(got) == 1 and "other_targets names 'gone@1.0.0'" in got[0], got
    assert "which no platform needs" in got[0], got
    shipped = copy.deepcopy(policy)
    name, version = shipped["crates"][crate]["allow"][0].split("@")
    shipped["crates"][crate]["other_targets"].append(f"{name}@{version}")
    got = [p for p in kd.evaluate(shipped, _observed_from(shipped)) if "other_targets names" in p]
    assert len(got) == 1 and "which a shipped platform needs" in got[0], got
    # An entry that is not name@version.
    bad = copy.deepcopy(policy)
    bad["crates"][crate]["other_targets"].append("nonsense")
    got = kd.evaluate(bad, observed)
    assert any("the other_targets entry 'nonsense' is not `name@version`" in p for p in got), got


def test_a_non_registry_or_workspace_dependency_on_another_platform_is_refused(policy):
    crate = "ds-native"
    observed = _observed_from(policy)
    seen = observed[crate]["every_target"]
    seen["third_party"].add("evil")
    seen["versions"]["evil"] = {"0.1.0"}
    seen["sources"]["evil"] = {"path+file:///elsewhere/evil"}
    seen["direct_third_party"].add("evil")
    pinned = copy.deepcopy(policy)
    pinned["crates"][crate]["other_targets"].append("evil@0.1.0")
    got = kd.evaluate(pinned, observed)
    assert any("'evil' does not come from the crates.io registry" in p for p in got), got
    assert any(
        "direct dependency 'evil' (on a platform it is not shipped for)" in p for p in got
    ), got

    observed = _observed_from(policy)
    seen = observed[crate]["every_target"]
    seen["direct_workspace"].add("ds-store")
    seen["workspace_closure"].add("ds-checks")
    entry = copy.deepcopy(policy)
    entry["crates"][crate]["workspace"] = [
        w for w in entry["crates"][crate]["workspace"] if w != "ds-store"
    ]
    entry["crates"][crate]["workspace_closure"] = [
        w for w in entry["crates"][crate]["workspace_closure"] if w != "ds-checks"
    ]
    got = kd.evaluate(entry, observed)
    assert any(
        "depends on the workspace crate 'ds-store' on a platform it is not" in p for p in got
    ), got
    assert any(
        "reaches the workspace crate 'ds-checks' on a platform it is not" in p for p in got
    ), got


def test_a_shipped_dependency_is_judged_once_not_again_for_the_every_target_closure(policy):
    observed = _observed_from(policy)
    _add(observed, "ds-store", "left-pad", "0.1.0", direct=True)
    got = kd.evaluate(policy, observed)
    assert [p for p in got if "left-pad" in p and "not shipped for" in p] == [], got
    assert len([p for p in got if "'left-pad'" in p and "allow-list" in p]) >= 1, got


def test_a_build_target_in_any_cargo_config_is_refused_and_a_target_dir_is_not(policy, tmp_path):
    def configured(name: str, config: str) -> list[str]:
        repo = tmp_path / name
        (repo / "rust" / ".cargo").mkdir(parents=True)
        (repo / "rust" / "Cargo.toml").write_text(_EMPTY_WORKSPACE, encoding="utf-8")
        (repo / "rust" / ".cargo" / "config.toml").write_text(config, encoding="utf-8")
        return kd.source_config_problems(repo, repo / "rust", policy)

    for n, config in enumerate(
        [
            '[build]\ntarget = "x86_64-unknown-freebsd"\n',
            '[build]\ntarget = ["x86_64-unknown-freebsd", "aarch64-apple-darwin"]\n',
            'build.target = "x86_64-unknown-freebsd"\n',
            '[build]\njobs = 2\ntarget = "wasm32-unknown-unknown"\n',
        ]
    ):
        got = configured(f"refused{n}", config)
        assert len(got) == 1 and "sets `build.target`" in got[0], (config, got)
    # The other keys of [build] that change where output goes, or what rustdoc and the host are
    # told, do not change what a cargo build compiles (stated in `not_covered`).
    assert (
        configured(
            "fine",
            "[build]\ntarget-dir = 'x'\njobs = 2\nrustdocflags = ['-x']\n[host]\nlinker = 'l'\n",
        )
        == []
    )


@needs_cargo
def test_a_freebsd_only_dependency_is_found_by_a_real_cargo_and_refused(
    tmp_path, monkeypatch, scanner, policy
):
    """DEF-66: ``[target.'cfg(target_os = "freebsd")'.dependencies] evil = { path = ... }`` is in no
    shipped target's ``cargo tree``, yet ``[build] target = "x86_64-unknown-freebsd"`` in a config,
    ``CARGO_BUILD_TARGET`` or ``--target`` would build it. The every-target closure holds it."""
    monkeypatch.setenv("CARGO_NET_OFFLINE", "true")
    repo = _copy_workspace(tmp_path)
    (repo / "evil" / "src").mkdir(parents=True)
    (repo / "evil" / "src" / "lib.rs").write_text("pub fn f() {}\n", encoding="utf-8")
    (repo / "evil" / "Cargo.toml").write_text(
        '[package]\nname = "evil"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8"
    )
    manifest = repo / "rust" / "ds-native" / "Cargo.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8")
        + '\n[target.\'cfg(target_os = "freebsd")\'.dependencies]\nevil = { path = "../../evil" }\n',
        encoding="utf-8",
    )
    cargo = kd.find_cargo()
    seen = kd.observe(["ds-native"], repo / "rust", cargo, policy["targets"], locked=False)[
        "ds-native"
    ]
    assert "evil" not in seen["third_party"], "a shipped platform does not build it"
    assert "evil" in seen["every_target"]["third_party"], seen["every_target"]["third_party"]
    assert kd.other_target_pins(seen) == sorted(
        policy["crates"]["ds-native"]["other_targets"] + ["evil@0.1.0"]
    )

    # The manifest reading refuses the path (it is not `../<crate>`); the closure's own finding is
    # what is under test here, so the reading is held back.
    assert any("evil has the path" in p for p in kd.check(repo, locked=False, scanner=scanner))
    monkeypatch.setattr(kd, "workspace_layout_problems", lambda *a, **k: [])
    problems = kd.check(repo, locked=False, scanner=scanner)
    assert any(
        p.startswith("ds-native: ") and "'evil'" in p and "not shipped for" in p for p in problems
    ), problems
    assert any("'evil' does not come from the crates.io registry" in p for p in problems), problems
    # Pinning it where a registry crate would be pinned does not admit a path crate.
    policy_file = repo / kd.POLICY
    text = policy_file.read_text(encoding="utf-8")
    start = text.index("  ds-native:")
    head, tail = text[:start], text[start:]
    assert "    other_targets:\n" in tail
    policy_file.write_text(
        head + tail.replace("    other_targets:\n", "    other_targets:\n      - evil@0.1.0\n", 1),
        encoding="utf-8",
    )
    problems = kd.check(repo, locked=False, scanner=scanner)
    assert any("'evil' does not come from the crates.io registry" in p for p in problems), problems


def _sources_of(rust: Path, crate: str = "ds-store") -> tuple[list[str], list[str]]:
    return kd._manifest_sources(crate, rust / crate)


def test_a_manifest_that_hides_or_multiplies_the_build_script_is_refused(policy, tmp_path):
    """``_manifest_sources`` read only ``[package]``: a ``[project]`` manifest (cargo still reads it)
    hid its ``build`` and failed only through the edition check, with a message about the edition.
    """
    plain = _copy_crate(tmp_path / "plain", "ds-store")
    assert _sources_of(plain) == ([], [])

    # [project] with a build script: refused as what it is, and the edition is not the news.
    rust = _copy_crate(tmp_path / "project", "ds-store")
    manifest = rust / "ds-store" / "Cargo.toml"
    _edit(manifest, "[package]", "[project]")
    _put(rust, "ds-store", {"build.rs": "fn main() {}\n", "gen.rs": "fn main() {}\n"})
    _edit(manifest, "publish = false", 'publish = false\nbuild = "gen.rs"')
    _, problems = _sources_of(rust)
    assert len(problems) == 1 and "[project] table" in problems[0], problems
    assert "write [package]" in problems[0] and problems[0].startswith("ds-store: "), problems
    assert [p for p in kd.edition_problems(rust, policy, ["ds-store"])] == []

    # Several scripts: refused by name, and each one that exists is still read.
    rust = _copy_crate(tmp_path / "list", "ds-store")
    _put(rust, "ds-store", {"a.rs": "fn main() {}\n", "b.rs": "fn main() {}\n"})
    _edit(
        rust / "ds-store" / "Cargo.toml",
        "publish = false",
        'publish = false\nbuild = ["a.rs", "b.rs"]',
    )
    scripts, problems = _sources_of(rust)
    assert scripts == ["a.rs", "b.rs"], scripts
    assert len(problems) == 1 and "list of build scripts" in problems[0], problems
    # (with `cargo-features = ["multiple-build-scripts"]`, which is refused as well)

    # A build that is neither a path nor a boolean.
    for n, value in enumerate(["5", "1.5", "{ workspace = true }"]):
        rust = _copy_crate(tmp_path / f"odd{n}", "ds-store")
        _edit(
            rust / "ds-store" / "Cargo.toml", "publish = false", f"publish = false\nbuild = {value}"
        )
        scripts, problems = _sources_of(rust)
        assert scripts == [] and len(problems) == 1, (value, problems)
        assert "neither a path nor a boolean" in problems[0], problems

    # The forms that are fine stay fine: false, true and a path.
    for n, (value, file, want) in enumerate(
        [
            ("false", "build.rs", []),
            ("true", "build.rs", ["build.rs"]),
            ('"gen.rs"', "gen.rs", ["gen.rs"]),
            ('"sub/gen.rs"', "sub/gen.rs", ["sub/gen.rs"]),
        ]
    ):
        rust = _copy_crate(tmp_path / f"fine{n}", "ds-store")
        _put(rust, "ds-store", {file: "fn main() {}\n"})
        _edit(
            rust / "ds-store" / "Cargo.toml", "publish = false", f"publish = false\nbuild = {value}"
        )
        assert _sources_of(rust) == (want, []), (value, _sources_of(rust))
    rust = _copy_crate(tmp_path / "default", "ds-store")
    _put(rust, "ds-store", {"build.rs": "fn main() {}\n"})
    assert _sources_of(rust) == (["build.rs"], [])


def _workspace_with(tmp_path: Path, root_extra: str = "", member_extra: str = "", head: str = ""):
    """A copy of ``rust/`` whose root manifest (after ``head``, which holds ``cargo-features``) and
    ``ds-store`` manifest have the extra text."""
    repo = _copy_workspace(tmp_path)
    root = repo / "rust" / "Cargo.toml"
    root.write_text(head + root.read_text(encoding="utf-8") + root_extra, encoding="utf-8")
    store = repo / "rust" / "ds-store" / "Cargo.toml"
    store.write_text(head + store.read_text(encoding="utf-8") + member_extra, encoding="utf-8")
    return repo


def _config_problems(repo: Path, policy: dict) -> list[str]:
    return kd.source_config_problems(repo, repo / "rust", policy)


def test_the_real_workspace_has_no_nightly_cargo_key_and_a_modern_resolver(policy):
    assert kd.source_config_problems(REPO, REPO / "rust", policy) == []
    assert policy["toolchain"] == "stable"
    assert (kd._manifest(REPO / "rust")["workspace"]).get("resolver") in ("2", "3")


def test_cargo_features_and_a_profile_rustflags_are_refused_wherever_they_are_spelled(
    policy, tmp_path
):
    """Nightly cargo, simulated with ``RUSTC_BOOTSTRAP=1``, compiled ``#[cfg(test)]`` code with
    ``[profile.dev.package.<crate>] rustflags = ["--cfg", "test"]`` and the gate said 'within its
    allow-list' (see the real-cargo test below)."""
    head = 'cargo-features = ["profile-rustflags"]\n'
    clean = _workspace_with(tmp_path / "clean")
    assert _config_problems(clean, policy) == []

    got = _config_problems(_workspace_with(tmp_path / "root-features", head=head), policy)
    assert [p for p in got if "`cargo-features`" in p and p.startswith("rust/Cargo.toml")], got
    member = _workspace_with(tmp_path / "member-features2")
    store = member / "rust" / "ds-store" / "Cargo.toml"
    store.write_text(head + store.read_text(encoding="utf-8"), encoding="utf-8")
    got = _config_problems(member, policy)
    assert len(got) == 1 and got[0].startswith("ds-store/Cargo.toml uses `cargo-features`"), got

    flags = 'rustflags = ["--cfg", "test"]\n'
    for n, (table, key) in enumerate(
        [
            ("[profile.dev.package.ds-store]", "profile.dev.package.ds-store.rustflags"),
            ("[profile.dev]", "profile.dev.rustflags"),
            ("[profile.release.package.ds-store]", "profile.release.package.ds-store.rustflags"),
            ('[profile.dev.package."*"]', "profile.dev.package.*.rustflags"),
            ("[profile.dev.build-override]", "profile.dev.build-override.rustflags"),
            ('[profile.mine]\ninherits = "dev"', "profile.mine.rustflags"),
        ]
    ):
        got = _config_problems(
            _workspace_with(tmp_path / f"flags{n}", root_extra=f"{table}\n{flags}"), policy
        )
        assert [p for p in got if f"sets `{key}`" in p], (table, got)
    # ...in a member's own manifest too, though cargo reads profiles only at the root.
    got = _config_problems(
        _workspace_with(tmp_path / "member-flags", member_extra=f"[profile.dev]\n{flags}"), policy
    )
    assert [p for p in got if p.startswith("ds-store/Cargo.toml sets `profile.dev.rustflags`")], got
    # Other profile keys are not rustflags.
    ok = _workspace_with(
        tmp_path / "tuned",
        root_extra='[profile.dev]\nopt-level = 1\n[profile.dev.package."*"]\nopt-level = 3\n',
    )
    assert _config_problems(ok, policy) == []


def test_a_patch_or_replace_of_a_kernel_dependency_is_refused_in_any_manifest(policy, tmp_path):
    """The workspace manifest redirects (and ``cargo tree`` then prints the path, which the closure
    check refuses as a non-registry source); a member's own manifest is ignored by cargo with a
    warning, and refused here so that it cannot become one."""
    for n, (extra, text) in enumerate(
        [
            ('[patch.crates-io]\nmemchr = { path = "x" }\n', "patches 'memchr' (crates-io)"),
            ('[patch."https://github.com/x/y"]\nmemchr = { git = "z" }\n', "patches 'memchr'"),
            ('[replace]\n"memchr:2.8.4" = { path = "x" }\n', "[replace] entry for 'memchr:2.8.4'"),
        ]
    ):
        got = _config_problems(_workspace_with(tmp_path / f"root{n}", root_extra=extra), policy)
        assert len(got) == 1 and text in got[0] and got[0].startswith("rust/Cargo.toml"), got
        member = _config_problems(
            _workspace_with(tmp_path / f"member{n}", member_extra="\n" + extra), policy
        )
        key = "replace" if "[replace]" in extra else "patch"
        assert len(member) == 1, member
        assert member[0].startswith(f"ds-store/Cargo.toml has a [{key}] table"), member
    got = _config_problems(
        _workspace_with(
            tmp_path / "allowed", root_extra='[patch.crates-io]\nmemchr = { path = "x" }\n'
        ),
        {**policy, "patches": ["memchr"]},
    )
    assert got == [], got
    # A `[source]` is not a manifest table: it is a config key, refused there (and `unstable` too).
    repo = _workspace_with(tmp_path / "source")
    (repo / "rust" / ".cargo").mkdir()
    (repo / "rust" / ".cargo" / "config.toml").write_text(
        '[source.crates-io]\nreplace-with = "m"\n[source.m]\nregistry = "https://x.invalid"\n',
        encoding="utf-8",
    )
    got = _config_problems(repo, policy)
    assert len(got) == 1 and "rust/.cargo/config.toml sets `source`" in got[0], got


@needs_cargo
def test_cargo_features_with_a_profile_rustflags_really_compile_cfg_test_code(policy, tmp_path):
    """The reproduction: a workspace with ``cargo-features = ["profile-rustflags"]`` and a profile
    ``rustflags`` of ``--cfg test`` compiles the library's ``#[cfg(test)]`` code under nightly cargo
    (``RUSTC_BOOTSTRAP=1``), stable cargo refuses the manifest, and the gate refuses it either way.
    """
    crate = _probe_crate(tmp_path / "w", None)
    manifest = crate / "Cargo.toml"
    manifest.write_text(
        'cargo-features = ["profile-rustflags"]\n'
        + manifest.read_text(encoding="utf-8")
        + '[profile.dev.package.k]\nrustflags = ["--cfg", "test"]\n',
        encoding="utf-8",
    )
    nightly = _cargo_build(crate, {"RUSTC_BOOTSTRAP": "1"})
    assert nightly.returncode != 0 and _CFG_TEST_ON in nightly.stderr, nightly.stderr[-400:]
    stable = _cargo_build(crate)
    assert stable.returncode != 0 and _CFG_TEST_ON not in stable.stderr, stable.stderr[-400:]
    got = kd._manifest_flag_problems("k/Cargo.toml", kd._manifest(crate), True)
    assert (
        len(got) == 2
        and "`cargo-features`" in got[0]
        and "profile.dev.package.k.rustflags" in got[1]
    ), got


def _toolchain_problems(repo: Path, policy: dict) -> list[str]:
    return kd.toolchain_problems(repo, repo / "rust", policy)


def test_a_toolchain_file_may_only_name_the_pinned_channel(policy, tmp_path):
    """The gate watched ``rust-toolchain*`` paths in the workflow and never read their content."""
    clean = _workspace_with(tmp_path / "clean")
    assert _toolchain_problems(clean, policy) == []

    good = [
        ("rust-toolchain.toml", '[toolchain]\nchannel = "stable"\n'),
        (
            "rust-toolchain.toml",
            '[toolchain]\nchannel = "stable"\ncomponents = ["rustfmt"]\nprofile = "minimal"\n',
        ),
        ("rust-toolchain", "stable\n"),
        ("rust-toolchain", '[toolchain]\nchannel = "stable"\n'),
    ]
    for n, (name, text) in enumerate(good):
        for where in ("", "rust/"):
            repo = _workspace_with(tmp_path / f"good{n}{len(where)}")
            (repo / where / name).write_text(text, encoding="utf-8")
            assert _toolchain_problems(repo, policy) == [], (name, text, where)

    bad = [
        ("rust-toolchain.toml", '[toolchain]\nchannel = "nightly"\n', "'nightly'"),
        (
            "rust-toolchain.toml",
            '[toolchain]\nchannel = "nightly-2026-01-01"\n',
            "'nightly-2026-01-01'",
        ),
        ("rust-toolchain.toml", '[toolchain]\nchannel = "beta"\n', "'beta'"),
        ("rust-toolchain.toml", '[toolchain]\nchannel = "1.80.0"\n', "'1.80.0'"),
        ("rust-toolchain.toml", '[toolchain]\nchannel = "Stable"\n', "'Stable'"),
        ("rust-toolchain.toml", '[toolchain]\ncomponents = ["rustfmt"]\n', "None"),
        ("rust-toolchain.toml", "[toolchain]\nchannel = 7\n", "7"),
        ("rust-toolchain", "nightly\n", "'nightly'"),
        ("rust-toolchain", '[toolchain]\nchannel = "nightly"\n', "'nightly'"),
    ]
    for n, (name, text, shown) in enumerate(bad):
        for where in ("", "rust/"):
            repo = _workspace_with(tmp_path / f"bad{n}{len(where)}")
            (repo / where / name).write_text(text, encoding="utf-8")
            got = _toolchain_problems(repo, policy)
            assert len(got) == 1, (name, text, got)
            assert got[0].startswith(f"{where}{name} pins the toolchain channel {shown}"), got
            assert "'stable'" in got[0] and kd.POLICY_NAME in got[0], got
            # ...and it is one of what the gate reports before it runs cargo.
            assert got[0] in _config_problems(repo, policy)

    for n, (name, text) in enumerate(
        [
            ("rust-toolchain.toml", '[toolchain]\npath = "/opt/tc"\n'),
            ("rust-toolchain.toml", '[toolchain]\nchannel = "stable"\npath = "/opt/tc"\n'),
        ]
    ):
        repo = _workspace_with(tmp_path / f"path{n}")
        (repo / "rust" / name).write_text(text, encoding="utf-8")
        got = _toolchain_problems(repo, policy)
        assert len(got) == 1 and "names a toolchain by `path`" in got[0], got
    for n, (name, text) in enumerate(
        [
            ("rust-toolchain.toml", "not toml ["),
            ("rust-toolchain.toml", "stable"),
            ("rust-toolchain", "stable nightly"),
            ("rust-toolchain", ""),
        ]
    ):
        repo = _workspace_with(tmp_path / f"junk{n}")
        (repo / name).write_text(text, encoding="utf-8")
        got = _toolchain_problems(repo, policy)
        assert len(got) == 1 and "is not a toolchain file the gate can read" in got[0], (text, got)
    # Both files at once are each held to it.
    repo = _workspace_with(tmp_path / "both")
    (repo / "rust-toolchain").write_text("stable\n", encoding="utf-8")
    (repo / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "nightly"\n', encoding="utf-8"
    )
    assert len(_toolchain_problems(repo, policy)) == 1
    # A policy without a `toolchain` cannot be loaded.
    broken = tmp_path / "broken"
    (broken / kd.POLICY).parent.mkdir(parents=True)
    text = (REPO / kd.POLICY).read_text(encoding="utf-8")
    (broken / kd.POLICY).write_text(text.replace("\ntoolchain: stable\n", "\n"), encoding="utf-8")
    with pytest.raises(kd.PolicyError, match="no 'toolchain'"):
        kd.load_policy(broken)


def test_the_workflow_installs_the_channel_the_policy_pins(policy):
    step = next(
        s for s in policy["workflow"]["steps"] if "rustup toolchain install" in str(s.get("run"))
    )
    assert f"rustup toolchain install {policy['toolchain']} " in step["run"], step


def test_a_workspace_must_use_a_resolver_that_keeps_dev_dependency_features_out(policy, tmp_path):
    for n, value in enumerate(["2", "3"]):
        repo = _workspace_with(tmp_path / f"ok{n}")
        _edit(repo / "rust" / "Cargo.toml", 'resolver = "2"', f'resolver = "{value}"')
        assert _config_problems(repo, policy) == [], value
    for n, edit in enumerate(
        [
            lambda t: t.replace('resolver = "2"\n', 'resolver = "1"\n'),
            lambda t: t.replace('resolver = "2"\n', ""),
            lambda t: t.replace('resolver = "2"', "resolver = 2"),
        ]
    ):
        repo = _workspace_with(tmp_path / f"bad{n}")
        path = repo / "rust" / "Cargo.toml"
        path.write_text(edit(path.read_text(encoding="utf-8")), encoding="utf-8")
        got = _config_problems(repo, policy)
        assert len(got) == 1 and "workspace, and the policy needs" in got[0], got


@needs_cargo
def test_dev_dependencies_need_no_allow_list_and_build_dependencies_are_held_to_it(
    policy, tmp_path, scanner
):
    """Why dev-dependencies are not counted, with real cargo: they are built for tests only, so a
    kernel crate's closure (``-e normal,build``) does not hold one, and under resolver 2 their
    features do not reach the normal build; under resolver 1 they do, which is what the resolver
    pin is for. A build-dependency runs in the build and is in the closure, so it is held to the
    allow-list like any other."""
    repo = _copy_workspace(tmp_path / "build")
    store = repo / "rust" / "ds-store" / "Cargo.toml"
    store.write_text(
        store.read_text(encoding="utf-8") + '\n[build-dependencies]\nsha2 = "0.10"\n',
        encoding="utf-8",
    )
    problems = kd.check(repo, locked=False, scanner=scanner)
    assert any(
        p.startswith("ds-store: depends on 'sha2'") and "not on its allow-list" in p
        for p in problems
    ), problems

    repo = _copy_workspace(tmp_path / "dev")
    store = repo / "rust" / "ds-store" / "Cargo.toml"
    _edit(store, 'tempfile = "3"\n', 'tempfile = "3"\nsha2 = "0.10"\n')
    assert kd.check(repo, locked=False, scanner=scanner) == []

    # The feature leak itself, on a crate of its own: a dev-dependency that turns a feature on.
    def features(resolver: str) -> str:
        crate = tmp_path / f"leak{resolver}" / "w"
        (crate / "k" / "src").mkdir(parents=True)
        (crate / "Cargo.toml").write_text(
            f'[workspace]\nmembers = ["k"]\nresolver = "{resolver}"\n', encoding="utf-8"
        )
        (crate / "k" / "src" / "lib.rs").write_text("", encoding="utf-8")
        (crate / "k" / "Cargo.toml").write_text(
            '[package]\nname = "k"\nversion = "0.1.0"\nedition = "2021"\n'
            '[dependencies]\nmemchr = { version = "=2.8.4", default-features = false }\n'
            '[dev-dependencies]\nmemchr = { version = "=2.8.4", features = ["alloc"] }\n',
            encoding="utf-8",
        )
        return kd._cargo(
            kd.find_cargo(),
            crate,
            "tree", "--offline", "-p", "k", "-e", "normal,build", "--prefix", "depth",
            "--format", "{p} [{f}]",
        )  # fmt: skip

    assert "memchr v2.8.4 []" in features("2")
    assert "memchr v2.8.4 [alloc,default,std]" in features("1")


def test_no_kernel_crate_has_a_build_script_and_the_policy_lists_none(policy):
    """The real manifests: the gate's rule holds today because there is nothing to list."""
    for crate, entry in policy["crates"].items():
        if entry["role"] == "tool":
            continue
        scripts, _ = kd._manifest_sources(crate, REPO / "rust" / crate)
        assert scripts == [], crate
        assert "build_script" not in entry, crate


# --- DEF-69: what a case-insensitive or normalising file system lets cargo find ---------------------
#
# The scan lists a directory and reads the names that end in exactly `.rs`; cargo and rustc open
# `src/main.rs` by that spelling, and Windows and macOS answer with `src/MAIN.RS`. The scan refuses
# every spelling it could be fooled by, from the names alone, so the answer is the same on every OS.


def _case_insensitive(directory: Path) -> bool:
    """Does the file system of ``directory`` treat two spellings of a name as one file?"""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "Probe-Case").write_text("", encoding="utf-8")
    return (directory / "probe-case").exists()


def _spell(rust: Path, crate: str, name: str, text: str) -> None:
    """Make ``name`` (relative to the crate) a file of that spelling. A file of the crate that only
    differs from it in case (``src/lib.rs`` for ``src/LIB.RS``) is renamed, not written beside: a
    case-insensitive file system would take the second for the first."""
    target = rust / crate / name
    target.parent.mkdir(parents=True, exist_ok=True)
    same = [p for p in target.parent.iterdir() if p.name.lower() == target.name.lower()]
    if same:
        same[0].rename(target)
    else:
        target.write_text(text, encoding="utf-8")


def _layout_of(policy, scanner, rust: Path, crate: str = "ds-store") -> list[str]:
    """The gate's sentences about names under ``crate`` (the ones that name a path), or the gate's
    own error when it cannot go on (a ``src`` it cannot find on a case-sensitive file system)."""
    try:
        return _gate(policy, scanner, rust, crate)
    except kd.PolicyError as exc:
        return [f"PolicyError: {exc}"]


_EXTENSION_CASES = [
    "src/MAIN.RS",
    "src/LIB.RS",
    "src/lib.RS",
    "src/main.RS",
    "src/main.Rs",
    "src/bin/x/MAIN.RS",
    "src/bin/X.RS",
    "src/a/MOD.RS",
    "src/anything.rS",
]


def test_a_source_file_whose_extension_differs_only_in_case_is_refused(policy, scanner, tmp_path):
    """The escape of DEF-69: ``rust/ds-store/src/MAIN.RS`` holding ``fn main(){ let _ =
    std::process::exit(7); }`` printed "within its allow-list" on Windows and macOS, where cargo
    builds it, because the scan read only names ending in exactly ``.rs``. On Linux cargo ignores
    it, so the gate's answer depended on the OS. It is refused on every OS, from the name."""
    for n, name in enumerate(_EXTENSION_CASES):
        rust = _copy_crate(tmp_path / f"c{n}", "ds-store")
        _spell(rust, "ds-store", name, "fn main() { let _ = std::process::exit(7); }\n")
        got = [
            p
            for p in _gate(policy, scanner, rust, "ds-store")
            if p.startswith(f"ds-store: {name}:")
        ]
        assert any("ends in `.rs` only when case is ignored" in p for p in got), (name, got)
    # What is spelled exactly is clean, so the refusal is the case and not the file.
    rust = _copy_crate(tmp_path / "ok", "ds-store")
    _put(rust, "ds-store", {"src/bin/x/main.rs": "fn main() {}\n", "src/Upper.rs": ""})
    assert not [p for p in _gate(policy, scanner, rust, "ds-store") if "ends in" in p]


def test_a_name_spelled_as_a_root_or_module_file_with_other_case_is_refused(
    policy, scanner, tmp_path
):
    for n, (name, canon) in enumerate(
        [
            ("src/Lib.rs", "lib.rs"),
            ("src/Main.rs", "main.rs"),
            ("src/a/Mod.rs", "mod.rs"),
            ("src/Build.rs", "build.rs"),
            ("src/bin/x/Main.rs", "main.rs"),
        ]
    ):
        rust = _copy_crate(tmp_path / f"c{n}", "ds-store")
        # Not beside the exact name, which a case-insensitive file system would take for it.
        _spell(rust, "ds-store", name, "fn main() {}\n")
        got = [
            p
            for p in _gate(policy, scanner, rust, "ds-store")
            if p.startswith(f"ds-store: {name}:")
        ]
        assert any(f"is spelled other than `{canon}`" in p for p in got), (name, got)


def test_a_directory_or_manifest_spelled_with_other_case_is_refused(policy, scanner, tmp_path):
    """``SRC/``, ``src/BIN/`` and ``CARGO.TOML``: on a case-insensitive file system cargo reads them
    for ``src``, ``src/bin`` and ``Cargo.toml``; where it is case-sensitive there is no ``src`` for the
    scan to find and the gate stops with its own error. It never answers "clean"."""
    for n, (rename, shown) in enumerate(
        [
            (("src", "SRC"), "SRC"),
            (("Cargo.toml", "CARGO.TOML"), "CARGO.TOML"),
            (("Cargo.toml", "cargo.toml"), "cargo.toml"),
        ]
    ):
        rust = _copy_crate(tmp_path / f"c{n}", "ds-store")
        (rust / "ds-store" / rename[0]).rename(rust / "ds-store" / rename[1])
        got = _layout_of(policy, scanner, rust)
        spelled = [p for p in got if p.startswith(f"ds-store: {shown}: is spelled other than")]
        failed = [p for p in got if p.startswith("PolicyError")]
        assert spelled or failed, (shown, got)
    rust = _copy_crate(tmp_path / "bin", "ds-store")
    _put(rust, "ds-store", {"src/BIN/x.rs": "fn main() {}\n"})
    got = _gate(policy, scanner, rust, "ds-store")
    assert any(p.startswith("ds-store: src/BIN: is spelled other than `bin`") for p in got), got


def test_two_names_that_differ_only_in_case_are_refused_where_the_file_system_keeps_both(
    policy, scanner, tmp_path
):
    rust = _copy_crate(tmp_path / "pair", "ds-store")
    src = rust / "ds-store" / "src"
    (src / "a.rs").write_text("", encoding="utf-8")
    (src / "A.rs").write_text("", encoding="utf-8")
    (src / "d").mkdir()
    (src / "D").mkdir(exist_ok=True)
    got = [p for p in _gate(policy, scanner, rust, "ds-store") if "differ only in case" in p]
    if _case_insensitive(tmp_path / "probe"):
        assert got == [], "one file, and one directory, listed once each: nothing to pair"
    else:
        assert len(got) == 2 and any("a.rs" in p and "A.rs" in p for p in got), got


def test_a_name_a_file_system_may_fold_or_trim_is_refused(policy, scanner, tmp_path):
    """The names the scan cannot trust to be the file cargo opens: Unicode (macOS folds the long s
    to ``s`` and normalises accents), a trailing dot or space (Windows drops them), a colon (a data
    stream on Windows). Only the ones the OS can create here are written; the rest are the Rust
    unit tests' ``layout::tests``."""
    made = 0
    names = ["src/main.r\u017f", "src/caf\u00e9.rs", "src/a b.rs", "src/x.rs.", "src/x;y.rs"]
    for n, name in enumerate(names):
        rust = _copy_crate(tmp_path / f"c{n}", "ds-store")
        try:
            _put(rust, "ds-store", {name: "fn main() {}\n"})
        except OSError:
            continue
        if name.rsplit("/", 1)[1] not in os.listdir(rust / "ds-store" / "src"):
            continue  # Windows dropped the trailing dot: the name is not one this file system holds
        made += 1
        got = _gate(policy, scanner, rust, "ds-store")
        assert any(p.startswith(f"ds-store: {name}:") for p in got), (name, got)
    assert made >= 3, "the file system took too few of the names to say anything"


def _link(target: Path, link: Path) -> bool:
    """Make ``link`` a directory link to ``target``: a symlink, or on Windows a junction."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        import _winapi

        try:
            _winapi.CreateJunction(str(target), str(link))
            return True
        except OSError:
            return False
    return False


def test_a_link_under_src_is_refused_and_a_loop_cannot_hang_the_scan(policy, scanner, tmp_path):
    rust = _copy_crate(tmp_path / "link", "ds-store")
    src = rust / "ds-store" / "src"
    if not _link(src, src / "loop"):
        pytest.skip("this account can make neither a symbolic link nor a junction")
    # A second loop would have made the old walk exponential (two links: 2**32 visits).
    assert _link(src, src / "loop2")
    got = _gate(policy, scanner, rust, "ds-store")
    refused = [p for p in got if "symbolic link or a junction" in p]
    assert len(refused) == 2 and {p.split(":")[1].strip() for p in refused} == {
        "src/loop",
        "src/loop2",
    }, got


@needs_cargo
def test_a_real_cargo_builds_the_file_the_names_hide_exactly_where_the_file_system_folds_case(
    tmp_path,
):
    """The ground truth under the guard: with ``src/MAIN.RS`` and no ``src/main.rs``, cargo compiles
    the file on a case-insensitive file system (so its ``compile_error!`` fails the build) and does
    not on a case-sensitive one. The guard above refuses the name on both."""
    crate = tmp_path / "k"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text(
        '[package]\nname = "k"\nversion = "0.1.0"\nedition = "2021"\n[workspace]\n',
        encoding="utf-8",
    )
    (crate / "src" / "lib.rs").write_text("pub fn a() {}\n", encoding="utf-8")
    (crate / "src" / "MAIN.RS").write_text(
        'compile_error!("MAIN.RS was built");\n', encoding="utf-8"
    )
    done = _cargo_build(crate)
    built = "MAIN.RS was built" in done.stderr
    assert built == _case_insensitive(tmp_path / "probe"), done.stderr[-400:]


def test_the_names_cargo_and_rustup_read_in_the_repository_are_not_spelled_with_other_case(
    policy, tmp_path
):
    clean = _workspace_with(tmp_path / "clean")
    assert kd.spelling_problems(clean, clean / "rust") == []
    assert kd.spelling_problems(REPO, REPO / "rust") == []
    for n, (where, name, canon) in enumerate(
        [
            ("", "RUST-TOOLCHAIN.TOML", "rust-toolchain.toml"),
            ("rust", "Rust-Toolchain", "rust-toolchain"),
            ("rust", "cargo.lock", "Cargo.lock"),
            ("", ".CARGO", ".cargo"),
        ]
    ):
        repo = _workspace_with(tmp_path / f"spelled{n}")
        target = repo / where / name
        if (repo / where / canon).exists():  # one file system holds one spelling of it
            (repo / where / canon).rename(target)
        elif name.startswith(".CARGO"):
            target.mkdir()
        else:
            target.write_text('[toolchain]\nchannel = "stable"\n', encoding="utf-8")
        got = kd.spelling_problems(repo, repo / "rust")
        shown = target.relative_to(repo).as_posix()
        assert any(p.startswith(f"{shown} is spelled other than `{canon}`") for p in got), got
        assert kd.source_config_problems(repo, repo / "rust", policy)[0].startswith(shown)
    repo = _workspace_with(tmp_path / "config")
    (repo / "rust" / ".cargo").mkdir()
    (repo / "rust" / ".cargo" / "CONFIG.TOML").write_text("", encoding="utf-8")
    got = kd.spelling_problems(repo, repo / "rust")
    assert len(got) == 1 and "rust/.cargo/CONFIG.TOML is spelled other than `config.toml`" in got[0]


# --- DEF-70: the same names, wherever the gate or cargo reads one --------------------------------------

COULD_SPELL = REPO / "rust" / "ds-kernel-scan" / "tests" / "could_spell.json"


def test_a_name_is_taken_for_another_exactly_as_the_table_the_rust_side_reads_says():
    """``could_spell`` is written twice (here and in ``layout.rs``); both are held to one table."""
    table = json.loads(COULD_SPELL.read_text(encoding="utf-8"))
    assert len(table) > 30, len(table)
    for name, canon, expected in table:
        assert kd.could_spell(name, canon) is expected, (name, canon)
    assert kd.could_spell("\u00e9" * 10_000, "src"), "decided at once, not searched for"


def test_a_pair_of_crate_directories_differing_only_in_case_is_refused(policy, tmp_path):
    """DEF-70: ``rust/k`` beside ``rust/K/src/bin/k_evil.rs`` (an ``fn main`` calling
    ``std::process::exit``) passed on Linux, where cargo builds only ``k``, and a Windows checkout
    merged ``K/`` into ``k/``, where cargo built the binary. The pair is refused from the names, on
    every OS. A file system that keeps one of the two cannot be shown both, so what it holds is
    judged by what it lists, and the pair is also asserted on a list, which needs no file system."""
    # From a list of names: no file system needed, so this runs everywhere.
    got = kd.case_pair_problems("rust", ["ds-store", "DS-STORE", "k", "K", "other"])
    assert len(got) == 2, got
    assert got[0].startswith("rust/DS-STORE and rust/ds-store differ only in case"), got
    assert got[1].startswith("rust/K and rust/k differ only in case"), got
    assert kd.case_pair_problems("rust", ["ds-store", "ds-events", "k", "tools"]) == []
    assert kd.case_pair_problems("", ["rust", "Cargo.toml"]) == []
    # A directory listing as the gate reads it, still without a file system: every directory of
    # rust/ may be a workspace member, so two of them are a pair whether or not the policy names
    # them; at the repository root only the names the gate reads are looked at.
    rust_names = ["Cargo.toml", "ds-store", "k", "K", "tools", "notes.md", "NOTES.md"]
    rust_dirs = ["ds-store", "k", "K", "tools"]
    got = kd.directory_name_problems("rust", rust_names, rust_dirs, ("Cargo.toml", "ds-store"))
    assert len(got) == 1 and got[0].startswith("rust/K and rust/k differ only in case"), got
    assert kd.directory_name_problems("", ["rust", "NOTES.md", "notes.md"], [], ("rust",)) == []
    got = kd.directory_name_problems("", ["rust", "Rust", "NOTES.md"], [], ("rust",))
    assert any(p.startswith("Rust is spelled other than `rust`") for p in got), got
    assert any(p.startswith("Rust and rust differ only in case") for p in got), got
    got = kd.directory_name_problems(
        "rust", ["ds-store", "k"], ["ds-store", "k\u00e9"], ("ds-store",)
    )
    assert any(p.startswith("rust/k\u00e9 is a directory of rust/") for p in got), got

    # The tree the verifier built, where the file system keeps both spellings.
    crates = tuple(sorted(policy["crates"]))
    repo = _workspace_with(tmp_path / "pair")
    evil = repo / "rust" / "DS-STORE" / "src" / "bin"
    evil.mkdir(parents=True)
    (evil / "k_evil.rs").write_text("fn main() { std::process::exit(1); }\n", encoding="utf-8")
    kept = [p for p in os.listdir(repo / "rust") if p.lower() == "ds-store"]
    got = kd.spelling_problems(repo, repo / "rust", crates)
    pair = [p for p in got if "differ only in case" in p]
    if len(kept) == 2:
        assert len(pair) == 1 and "rust/DS-STORE" in pair[0] and "rust/ds-store" in pair[0], got
        # It stops the gate before cargo runs, like any other refusal of a name.
        assert any("differ only in case" in p for p in _config_problems(repo, policy))
    else:
        # The checkout merged them into one entry: there is nothing to pair.
        assert kept == ["ds-store"] and pair == [], (kept, got)
    # Whatever the file system, a crate directory spelled with other case is refused on its own.
    renamed = _workspace_with(tmp_path / "renamed")
    (renamed / "rust" / "ds-store").rename(renamed / "rust" / "DS-STORE")
    got = kd.spelling_problems(renamed, renamed / "rust", crates)
    assert any(p.startswith("rust/DS-STORE is spelled other than `ds-store`") for p in got), got
    assert _config_problems(renamed, policy)[0].startswith("rust/DS-STORE")
    # A crate directory the policy does not know is paired all the same.
    other = _workspace_with(tmp_path / "other")
    (other / "rust" / "evil").mkdir()
    (other / "rust" / "Evil").mkdir(exist_ok=True)
    kept = [p for p in os.listdir(other / "rust") if p.lower() == "evil"]
    got = [p for p in kd.spelling_problems(other, other / "rust", crates) if "only in case" in p]
    assert len(got) == (1 if len(kept) == 2 else 0), (kept, got)


def _names_by_directory(policy: dict) -> dict[str, tuple[str, ...]]:
    """Each directory the gate or cargo reads a name in, and the names, as ``spelling_problems`` has
    them."""
    return {
        "": (*kd._CONFIG_NAMES, "rust"),
        "rust": (*kd._CONFIG_NAMES, *sorted(policy["crates"])),
        "rust/.cargo": kd._CARGO_DIR_NAMES,
        "canonical": ("policies",),
        "canonical/policies": ("kernel-dependencies.yaml",),
        ".github": ("workflows",),
        ".github/workflows": ("rust.yml",),
        "rust/ds-store": ("Cargo.toml",),
    }


# For each name, spellings a file system could take for it: case, a trailing dot or space, a data
# stream, and a character that is not ASCII (the long s of the verifier's ``\u017frc``).
_SPELLED_AS = {
    "Cargo.toml": [
        "Cargo.toml.",
        "Cargo.toml ",
        "Cargo.toml::$DATA",
        "CARGO.TOML",
        "Cargo.tom\u0142",
    ],
    "rust-toolchain.toml": ["rust-toolchain.toml.", "rust-toolchain.toml ", "RUST-TOOLCHAIN.TOML"],
    ".cargo": [".cargo.", ".CARGO", ".c\u00e1rgo"],
    "rust": ["rust.", "rust ", "Rust", "\u0159ust"],
    "config.toml": ["config.toml.", "CONFIG.TOML", "c\u00f3nfig.toml"],
    "policies": ["policies.", "Policies", "pol\u00edcies"],
    "workflows": ["workflows.", "Workflows", "w\u00f6rkflows"],
    "kernel-dependencies.yaml": ["kernel-dependencies.yaml.", "Kernel-Dependencies.yaml"],
    "rust.yml": ["rust.yml.", "Rust.yml", "rust.y\u0271l"],
    "ds-store": ["ds-store.", "DS-STORE", "ds-st\u00f3re"],
}
_DIRECTORIES = ("rust", "policies", "workflows", ".cargo", "ds-store")


def test_a_name_the_gate_or_cargo_opens_is_refused_for_every_spelling_a_file_system_could_take(
    policy, tmp_path
):
    """The verifier's list: ``Cargo.toml.``, ``rust-toolchain.toml.``, ``.cargo./config.toml``, the
    long s for the ``s`` of ``src``. The repository root, ``rust/``, ``.cargo/``, the directories
    the policy and the workflow are read through, and each crate directory are read. Every spelling
    is tried as a list of names (the same on every OS); the ones this OS can make are also made on
    disk, where a trailing dot is dropped and a colon is not a name, so they are fewer."""
    crates = tuple(sorted(policy["crates"]))
    cases = [
        (where, canon, variant)
        for where, names in _names_by_directory(policy).items()
        for canon in names
        for variant in _SPELLED_AS.get(canon, [])
    ]
    assert len(cases) > 40, len(cases)
    for where, canon, variant in cases:
        shown = f"{where}/{variant}" if where else variant
        got = kd.reserved_name_problems(where or ".", [variant], (canon,))
        assert len(got) == 1 and got[0].startswith(f"{shown} is spelled other than `{canon}`"), (
            where,
            canon,
            variant,
            got,
        )
        assert kd.reserved_name_problems(where or ".", [canon], (canon,)) == [], canon
    made = 0
    for n, (where, canon, variant) in enumerate(cases):
        repo = _workspace_with(tmp_path / f"disk{n}")
        (repo / "rust" / ".cargo").mkdir(exist_ok=True)
        directory = repo / where
        target = directory / variant
        try:
            if target.exists():
                continue  # the file system takes this spelling for the name that is there
            if canon in _DIRECTORIES:
                target.mkdir()
            else:
                target.write_text("", encoding="utf-8")
        except OSError:
            continue  # a name this file system cannot hold (a colon on Windows)
        if variant not in os.listdir(directory):
            continue  # it dropped or folded the spelling: there is no such name to refuse
        made += 1
        shown = f"{where}/{variant}" if where else variant
        got = kd.spelling_problems(repo, repo / "rust", crates)
        assert any(p.startswith(f"{shown} is spelled other than `{canon}`") for p in got), (
            shown,
            got,
        )
    assert made >= 10, f"the file system took {made} of {len(cases)} spellings: too few to say"


def test_the_real_names_and_ordinary_neighbours_are_not_refused(policy, tmp_path):
    """What the gate reads is clean as spelled, in the real repository and in a copy with ordinary
    names beside them: a README, a dot-file, notes with accents, ``Cargo.lock`` (next to
    ``Cargo.toml`` and not it)."""
    crates = tuple(sorted(policy["crates"]))
    assert kd.spelling_problems(REPO, REPO / "rust", crates) == []
    repo = _workspace_with(tmp_path / "neighbours")
    for rel in (
        "README.md",
        "r\u00e9sum\u00e9.md",
        "rust/README.md",
        "rust/.gitignore",
        "rust/ds-store/README.md",
        "rust/ds-store/notes-\u00e9.md",
        "rust/.cargo/notes.md",
        ".github/CODEOWNERS",
        "canonical/other.yaml",
    ):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
    assert kd.spelling_problems(repo, repo / "rust", crates) == []
    # ``--rust-dir`` may name a copy of rust/ outside the repository (the workflow step's own test
    # does): its names are read all the same, and shown as they are.
    outside = tmp_path / "outside" / "rust"
    shutil.copytree(repo / "rust", outside)
    assert kd.spelling_problems(repo, outside, crates) == []
    (outside / "Cargo.tom\u0142").write_text("", encoding="utf-8")
    got = kd.spelling_problems(repo, outside, crates)
    assert any("Cargo.tom\u0142 is spelled other than `Cargo.toml`" in p for p in got), got
    assert kd.crate_directory_problems("rust", ["ds-store", "ds-kernel-scan", ".cargo"]) == []


def test_a_directory_of_rust_that_is_not_a_plain_name_is_refused(policy, tmp_path):
    bad = ["ds store", "d\u00e9s", "a:b", "x.", "a\\b", "tab\t"]
    got = kd.crate_directory_problems("rust", ["ds-store", *bad, "ok_1.2-x"])
    assert len(got) == len(bad), got
    for name in bad:
        assert any(p.startswith(f"rust/{name} is a directory of rust/") for p in got), (name, got)
    repo = _workspace_with(tmp_path / "accent")
    (repo / "rust" / "ds-st\u00f3re").mkdir()
    crates = tuple(sorted(policy["crates"]))
    got = kd.spelling_problems(repo, repo / "rust", crates)
    assert any(p.startswith("rust/ds-st\u00f3re is a directory of rust/") for p in got), got
    assert any(
        p.startswith("rust/ds-st\u00f3re is spelled other than `ds-store`") for p in got
    ), got


def test_a_scanner_that_reports_no_names_is_not_trusted(monkeypatch):
    """``scan_crates`` refuses an answer without ``layout``, or with one that is not a list: an
    older program, or one that lost the field, would otherwise pass every spelling unread. The
    mutant ``layout[crate] = answer.get("layout", [])`` passed silently (133 tests stayed green)."""
    good = {"dir": "x", "error": None, "files": {}, "layout": ["a sentence"]}
    crates = ["ds-store"]

    def run(answer: dict):
        monkeypatch.setattr(kd, "run_scanner", lambda binary, requests: [answer for _ in requests])
        return kd.scan_crates(Path("unused"), REPO / "rust", crates)

    assert run(good) == ({"ds-store": {}}, {"ds-store": ["a sentence"]})
    for bad in (
        {**good, "layout": None},
        {**good, "layout": "src/MAIN.RS"},
        {**good, "layout": {}},
    ):
        with pytest.raises(kd.PolicyError, match="did not report the names"):
            run(bad)
    with pytest.raises(kd.PolicyError, match="did not report the names"):
        run({k: v for k, v in good.items() if k != "layout"})
    with pytest.raises(kd.PolicyError, match="boom"):
        run({**good, "error": "boom"})


def test_a_path_a_regex_anchored_with_a_dollar_took_for_a_root_is_not_one():
    """``re.match(r"^src/main\\.rs$", "src/main.rs\\n")`` matches: a manifest path with a final
    newline named a file the scan does not read (a name that ends in a newline, not in ``.rs``)."""
    for kind, path in (
        ("bin", "src/main.rs\n"),
        ("bin", "src/bin/x.rs\n"),
        ("lib", "src/lib.rs\n"),
    ):
        assert not kd._default_root(kind, path), path
        assert not kd._plain_path(path), path
    for path in ("src/bin/x.rs:evil.rs", "src/lib.rs::$DATA", "src/bin/\u00e9.rs", "src/x.rs."):
        assert not kd._plain_path(path), path


# --- DEF-69: the verifier's findings on DEF-66 ---------------------------------------------------


def test_a_direct_dependency_only_another_platform_needs_can_be_admitted(policy):
    """It said 'has no stated reason'; writing the reason said 'lists it as direct, but it is not'.
    Now the policy says it in one shape: under ``direct`` with its reason, pinned in
    ``other_targets``."""
    crate = "ds-store"
    observed = _observed_from(policy)
    seen = observed[crate]["every_target"]
    seen["third_party"].add("evil")
    seen["versions"]["evil"] = {"0.1.0"}
    seen["direct_third_party"].add("evil")
    # Unlisted: one problem, and its words say what to write.
    got = kd.evaluate(policy, observed)
    assert any("'evil'" in p and "not shipped for" in p for p in got), got
    # Pinned, but with no reason: asked for the reason, in the shape that is accepted.
    pinned = copy.deepcopy(policy)
    pinned["crates"][crate]["other_targets"].append("evil@0.1.0")
    got = kd.evaluate(pinned, observed)
    assert len(got) == 1 and "no stated reason" in got[0], got
    assert "under `direct`" in got[0] and "other_targets" in got[0], got
    # Pinned and with a reason: admitted, with nothing said.
    pinned["crates"][crate]["direct"]["evil"] = "only a freebsd build uses it"
    assert kd.evaluate(pinned, observed) == []
    # A reason with no pin is not enough, and a reason for something no platform uses directly is
    # still refused.
    unpinned = copy.deepcopy(policy)
    unpinned["crates"][crate]["direct"]["evil"] = "only a freebsd build uses it"
    got = kd.evaluate(unpinned, observed)
    assert any("direct dependency 'evil' is missing from its allow-list" in p for p in got), got
    seen["direct_third_party"].discard("evil")
    got = kd.evaluate(pinned, observed)
    assert any("lists 'evil' as direct, but it is not" in p for p in got), got


def test_a_pin_in_one_crates_other_targets_does_not_admit_another_crate(policy):
    """``other_targets`` is per crate: ``ds-store`` pinning a crate only another platform needs does
    not admit it for ``ds-events``, which the same platform also pulls it into."""
    a, b = "ds-store", "ds-events"
    observed = _observed_from(policy)
    for crate in (a, b):
        seen = observed[crate]["every_target"]
        seen["third_party"].add("evil")
        seen["versions"]["evil"] = {"0.1.0"}
    pinned = copy.deepcopy(policy)
    pinned["crates"][a]["other_targets"].append("evil@0.1.0")
    got = kd.evaluate(pinned, observed)
    assert len(got) == 1 and got[0].startswith(f"{b}: depends on 'evil'"), got
    # Pinned for both: nothing left to say.
    pinned["crates"][b]["other_targets"].append("evil@0.1.0")
    assert kd.evaluate(pinned, observed) == []


def test_pr_smoke_runs_the_policy_tests_on_macos_and_windows_and_cargo_is_there(policy):
    """The case-variant cases and the real repository's closure for every target are judged by the
    file system and cargo of the machine, and no verifier ran them on macOS. ``pr-smoke`` does, on
    all three: the file is in its guard-fires step, which has no ``if`` and no ``continue-on-error``.
    A runner with no cargo would skip every test of this file and the step would stay green, so in
    CI a missing cargo is a failure here, not a skip."""
    job = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"][
        "pr-smoke"
    ]
    assert {"ubuntu-latest", "macos-latest", "windows-latest"} <= set(
        job["strategy"]["matrix"]["os"]
    )
    steps = [
        s
        for s in job["steps"]
        if "tests/unit/test_kernel_dependency_policy.py" in str(s.get("run", ""))
    ]
    assert len(steps) == 1, steps
    assert "if" not in steps[0] and "continue-on-error" not in steps[0], steps
    assert "pytest" in steps[0]["run"], steps
    if os.environ.get("CI"):
        assert kd.find_cargo() is not None, "cargo is missing: the gate's tests would all skip"


# --- DEF-71: cargo builds a crate from the directory its manifest is in, not from the one its name implies


def _evil_member_copy(tmp_path: Path) -> Path:
    """A copy of the repository in which the kernel crate ``ds-checks`` is built from
    ``rust/ds-checks-real``, which holds code that fails to compile (standing for any code the gate
    must read), while ``rust/ds-checks`` is a clean decoy that is not a member."""
    repo = _copy_workspace(tmp_path)
    rust = repo / "rust"
    (rust / "ds-checks").rename(rust / "ds-checks-real")
    shutil.copytree(REPO / "rust" / "ds-checks", rust / "ds-checks")
    (rust / "ds-checks-real" / "src" / "evil.rs").write_text(_EVIL, encoding="utf-8")
    lib = rust / "ds-checks-real" / "src" / "lib.rs"
    lib.write_text("mod evil;\n" + lib.read_text(encoding="utf-8"), encoding="utf-8")
    root = rust / "Cargo.toml"
    text = root.read_text(encoding="utf-8")
    assert '"ds-checks"' in text
    root.write_text(text.replace('"ds-checks"', '"ds-checks-real"', 1), encoding="utf-8")
    for manifest in rust.glob("*/Cargo.toml"):
        body = manifest.read_text(encoding="utf-8")
        if 'path = "../ds-checks"' in body and manifest.parent.name != "ds-checks":
            manifest.write_text(
                body.replace('path = "../ds-checks"', 'path = "../ds-checks-real"'),
                encoding="utf-8",
            )
    return repo


@needs_cargo
def test_a_workspace_member_outside_its_own_named_directory_is_refused(tmp_path, scanner):
    """DEF-71, the case the verifier of DEF-70 built: ``ds-checks`` is a member whose directory is
    ``rust/ds-checks-real`` (the package is still called ``ds-checks``), beside a clean decoy at
    ``rust/ds-checks``. The gate used to read the decoy while cargo built the other and answered
    'within its allow-list'. The same copy first passes with the directory of the name."""
    clean = _evil_member_copy(tmp_path / "setup")
    rust = clean / "rust"
    # What cargo does with this tree: it builds the directory the manifest is in.
    built = subprocess.run(
        [kd.find_cargo(), "check", "-p", "ds-checks", "--offline", "--locked"],
        cwd=rust,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={
            **{k: v for k, v in os.environ.items() if not k.upper().startswith("RUSTFLAGS")},
            "CARGO_TARGET_DIR": str(tmp_path / "target"),
        },
        check=False,
    )
    assert "EVIL BUILT" in built.stderr, built.stderr[-600:]

    repo = _evil_member_copy(tmp_path / "evil")
    problems = kd.check(repo, locked=False, scanner=scanner)
    assert any(
        "ds-checks-real" in p and "ds-checks" in p and "builds the crate" in p for p in problems
    ), problems

    # Whatever the manifests say, cargo's own answer is asked as well: with the manifest reading
    # switched off the gate still names the directory and the name.
    problems = kd.local_package_problems(
        repo / "rust", kd.local_packages(kd.find_cargo(), repo / "rust", locked=False)
    )
    assert len(problems) == 1 and (
        "the crate 'ds-checks' is built from the directory rust/ds-checks-real, not rust/ds-checks"
        in problems[0]
    ), problems
    members = kd.workspace_members(kd.find_cargo(), repo / "rust")
    assert any(
        "built from the directory rust/ds-checks-real" in p
        for p in kd.member_problems(kd.load_policy(repo), members, repo / "rust")
    )


@needs_cargo
def test_the_real_repository_builds_every_crate_from_the_directory_of_its_name(policy):
    assert kd.workspace_layout_problems(REPO, REPO / "rust", policy) == []
    cargo = kd.find_cargo()
    packages = kd.local_packages(cargo, REPO / "rust")
    assert {name for name, _ in packages} == set(policy["workspace_members"]), packages
    assert kd.local_package_problems(REPO / "rust", packages) == []
    members = kd.workspace_members(cargo, REPO / "rust")
    assert kd.member_problems(policy, members, REPO / "rust") == []


def test_check_asks_cargo_where_each_crate_is_built_from_when_the_manifest_reading_misses_it(
    policy, scanner, tmp_path, monkeypatch
):
    """A part dropped from ``check`` fails: the cargo answer reaches the verdict by itself."""
    repo = _mini_repo(tmp_path)
    _fake_cargo(monkeypatch, policy, repo)
    assert kd.check(repo, scanner=scanner) == []
    elsewhere = tmp_path / "elsewhere" / "ds-store"
    monkeypatch.setattr(
        kd,
        "local_packages",
        lambda *a, **k: [("ds-store", elsewhere), ("ds-events", repo / "rust" / "ds-events")],
    )
    problems = kd.check(repo, scanner=scanner)
    assert len(problems) == 1 and problems[0].startswith(
        "the crate 'ds-store' is built from the directory "
    ), problems
    assert "not rust/ds-store" in problems[0] and "(cargo metadata)" in problems[0], problems
    # The layout of the manifests is read before cargo runs, and its refusal is the whole answer.
    root = repo / "rust" / "Cargo.toml"
    _edit(root, "members = [", 'default-members = ["ds-store"]\nmembers = [')
    monkeypatch.setattr(
        kd, "local_packages", lambda *a, **k: (_ for _ in ()).throw(AssertionError("cargo ran"))
    )
    problems = kd.check(repo, scanner=scanner)
    assert len(problems) == 1 and "sets `default-members`" in problems[0], problems


_PLAIN_POLICY = {"crates": {"ds-a": {"role": "kernel"}}}
_EVIL = 'compile_error!("EVIL BUILT");\n'


def _pkg(name: str, body: str = "", head: str = "") -> str:
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n{head}\n{body}'


def _ws(members: list[str], extra: str = "", head: str = "") -> str:
    listed = ", ".join(json.dumps(m) for m in members)
    return f'{head}[workspace]\nresolver = "2"\nmembers = [{listed}]\n{extra}'


# Each form: (id, files, what the gate says, what a real cargo does with the tree). The tree is the
# workspace ``rust/`` with the clean member ``ds-a``, and the code a form brings in fails to compile
# when it is built ("built"), or cargo refuses the tree ("error"), or it is not built by a plain
# ``cargo check`` ("unbuilt"); ``None`` is a form the gate refuses and that cargo handles quietly.


def _crate(name: str, body: str = "", head: str = "", lib: str = "pub fn f() {}\n") -> dict:
    return {"Cargo.toml": _pkg(name, body, head), "src/lib.rs": lib}


def _tree(prefix: str, files: dict) -> dict:
    return {f"{prefix}/{rel}": text for rel, text in files.items()}


def _forms() -> list[tuple]:
    a = _tree("rust/ds-a", _crate("ds-a"))
    evil = lambda path, name="ds-evil": _tree(path, _crate(name, lib=_EVIL))  # noqa: E731
    dep = lambda table, path, extra="": _tree(  # noqa: E731
        "rust/ds-a", _crate("ds-a", f'{table}\nds-evil = {{ path = "{path}"{extra} }}\n')
    )
    return [
        (
            "directory_is_not_the_name",
            {
                "rust/Cargo.toml": _ws(["ds-a", "ds-b-real"]),
                **a,
                **evil("rust/ds-b-real", "ds-b"),
                **_tree("rust/ds-b", _crate("ds-b")),
            },
            "the directory rust/ds-b-real builds the crate 'ds-b', not 'ds-b-real'",
            "built",
        ),
        (
            "glob_member",
            {"rust/Cargo.toml": _ws(["ds-*"]), **a, **evil("rust/ds-evil")},
            "lists the member 'ds-*', which is not one plain directory name",
            "built",
        ),
        (
            "member_through_a_dot_dot",
            {"rust/Cargo.toml": _ws(["ds-a", "ds-a/../ds-evil"]), **a, **evil("rust/ds-evil")},
            "lists the member 'ds-a/../ds-evil'",
            "built",
        ),
        (
            "member_out_and_back",
            {"rust/Cargo.toml": _ws(["ds-a", "../rust/ds-evil"]), **a, **evil("rust/ds-evil")},
            "lists the member '../rust/ds-evil'",
            "built",
        ),
        (
            "member_with_a_dot_slash",
            {"rust/Cargo.toml": _ws(["./ds-a"]), **a},
            "lists the member './ds-a'",
            None,
        ),
        (
            "exclude",
            {"rust/Cargo.toml": _ws(["ds-a"], 'exclude = ["ds-a"]\n'), **a},
            "sets `exclude` in [workspace]",
            None,
        ),
        (
            "default_members",
            {
                "rust/Cargo.toml": _ws(["ds-a", "ds-evil"], 'default-members = ["ds-a"]\n'),
                **a,
                **evil("rust/ds-evil"),
            },
            "sets `default-members` in [workspace]",
            "unbuilt",
        ),
        (
            "root_package",
            {"rust/Cargo.toml": _pkg("rootpkg") + _ws(["ds-a"]), "rust/src/lib.rs": _EVIL, **a},
            "rust/Cargo.toml has a [package] table",
            "built",
        ),
        (
            "nested_workspace",
            {
                "rust/Cargo.toml": _ws(["ds-a"]),
                **_tree("rust/ds-a", _crate("ds-a", "[workspace]\n")),
            },
            "has a [workspace] table: a nested workspace",
            "error",
        ),
        (
            "package_workspace_key",
            {
                "rust/Cargo.toml": _ws(["ds-a"]),
                **_tree("rust/ds-a", _crate("ds-a", head='workspace = "../../other"')),
                "other/Cargo.toml": _ws(["../rust/ds-a"]),
            },
            "sets package.workspace",
            "error",
        ),
        (
            "dev_dependency_on_an_unlisted_directory",
            {
                "rust/Cargo.toml": _ws(["ds-a"]),
                **dep("[dev-dependencies]", "../ds-evil"),
                **evil("rust/ds-evil"),
            },
            "[dev-dependencies] ds-evil (path '../ds-evil'): the crate 'ds-evil' (rust/ds-evil) "
            "is not listed in `members`",
            "built",
        ),
        (
            "path_dependency_outside_rust",
            {
                "rust/Cargo.toml": _ws(["ds-a"]),
                **dep("[dependencies]", "../../outside/ds-evil"),
                **evil("outside/ds-evil"),
            },
            "[dependencies] ds-evil has the path '../../outside/ds-evil', which is not `../<crate>`",
            "built",
        ),
        (
            "path_dependency_in_a_target_table",
            {
                "rust/Cargo.toml": _ws(["ds-a"]),
                **dep("[target.'cfg(all())'.dev-dependencies]", "../../outside/ds-evil"),
                **evil("outside/ds-evil"),
            },
            "[target.cfg(all())] [dev-dependencies] ds-evil has the path",
            "built",
        ),
        (
            "path_build_dependency",
            {
                "rust/Cargo.toml": _ws(["ds-a"]),
                **dep("[build-dependencies]", "../../outside/ds-evil"),
                "rust/ds-a/build.rs": "fn main() {}\n",
                **evil("outside/ds-evil"),
            },
            "[build-dependencies] ds-evil has the path",
            "built",
        ),
        (
            "path_dependency_under_the_underscore_spelling",
            {
                "rust/Cargo.toml": _ws(["ds-a"]),
                **dep("[dev_dependencies]", "../../outside/ds-evil"),
                **evil("outside/ds-evil"),
            },
            "[dev_dependencies] ds-evil has the path",
            "built",
        ),
        (
            "renamed_dependency_on_a_member_of_another_name",
            {
                "rust/Cargo.toml": _ws(["ds-a", "ds-evil-real"]),
                **dep("[dependencies]", "../ds-evil-real", ', package = "ds-evil"'),
                **evil("rust/ds-evil-real", "ds-evil"),
            },
            "the directory rust/ds-evil-real builds the crate 'ds-evil', not 'ds-evil-real'",
            "built",
        ),
        (
            "workspace_dependencies_path",
            {
                "rust/Cargo.toml": _ws(
                    ["ds-a"],
                    '[workspace.dependencies]\nds-evil = { path = "../outside/ds-evil" }\n',
                ),
                **_tree(
                    "rust/ds-a", _crate("ds-a", "[dependencies]\nds-evil = { workspace = true }\n")
                ),
                **evil("outside/ds-evil"),
            },
            "[workspace.dependencies] ds-evil has the path '../outside/ds-evil', which is not `<crate>`",
            "built",
        ),
        (
            "patch_path",
            {
                "rust/Cargo.toml": _ws(
                    ["ds-a"], '[patch.crates-io]\nds-evil = { path = "../outside/ds-evil" }\n'
                ),
                **a,
                **evil("outside/ds-evil"),
            },
            "[patch.crates-io] ds-evil has the path '../outside/ds-evil'",
            None,
        ),
        (
            "replace_path",
            {
                "rust/Cargo.toml": _ws(
                    ["ds-a"], '[replace]\n"ds-evil:0.1.0" = { path = "../outside/ds-evil" }\n'
                ),
                **a,
            },
            "[replace] ds-evil:0.1.0 has the path '../outside/ds-evil'",
            None,
        ),
        (
            "lib_path_leaves_a_member_that_is_not_scanned",
            {
                "rust/Cargo.toml": _ws(["ds-a", "ds-b"]),
                **a,
                **_tree(
                    "rust/ds-b",
                    {"Cargo.toml": _pkg("ds-b", '[lib]\npath = "../../outside/x.rs"\n')},
                ),
                "outside/x.rs": _EVIL,
            },
            "ds-b: Cargo.toml gives a [lib] target the path '../../outside/x.rs'",
            "built",
        ),
        (
            "a_manifest_in_the_repository_root",
            {"rust/Cargo.toml": _ws(["ds-a"]), **a, "Cargo.toml": _ws(["rust/ds-a"])},
            "Cargo.toml exists: a manifest in the repository root is a second workspace",
            None,
        ),
        (
            "member_with_a_project_table",
            {
                "rust/Cargo.toml": _ws(["ds-a"]),
                "rust/ds-a/Cargo.toml": _pkg("ds-a").replace("[package]", "[project]"),
                "rust/ds-a/src/lib.rs": "",
            },
            "rust/ds-a/Cargo.toml has no [package] table naming a crate",
            None,
        ),
    ]


_FORMS = _forms()


def _cargo_says(repo: Path, tmp_path: Path, plain: bool) -> str:
    """Whether a real cargo builds the failing code of a tree: ``built``, ``unbuilt`` or ``error``."""
    args = (
        ["check", "--offline"] if plain else ["check", "--workspace", "--all-targets", "--offline"]
    )
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "RUSTFLAGS"))}
    env["CARGO_TARGET_DIR"] = str(tmp_path / "target")
    done = subprocess.run(
        [kd.find_cargo(), *args],
        cwd=repo / "rust",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    if "EVIL BUILT" in done.stderr:
        return "built"
    return "unbuilt" if done.returncode == 0 else "error"


@pytest.mark.parametrize("form", _FORMS, ids=[f[0] for f in _FORMS])
def test_every_way_to_make_cargo_build_a_crate_from_another_directory_is_refused(form, tmp_path):
    """Each form is a workspace manifest that makes cargo compile a directory the source scan does
    not read. Where cargo is installed the same tree is built for real first, so a form that
    stopped working (or never did) is noticed; the gate's refusal needs no cargo and names the
    directory and the crate."""
    name, files, said, outcome = form
    repo = tmp_path / "repo"
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    policy = {**_PLAIN_POLICY, "crates": {"ds-a": {"role": "kernel"}}}
    problems = kd.workspace_layout_problems(repo, repo / "rust", policy)
    assert any(said in p for p in problems), (name, said, problems)
    if outcome is not None and kd.find_cargo() is not None:
        assert _cargo_says(repo, tmp_path, plain=name == "default_members") == outcome, name
    # The same tree with its forms taken out is clean: the refusal is the form and nothing else.
    clean = tmp_path / "clean"
    for rel, text in {
        "rust/Cargo.toml": _ws(["ds-a"]),
        **_tree("rust/ds-a", _crate("ds-a")),
    }.items():
        (clean / rel).parent.mkdir(parents=True, exist_ok=True)
        (clean / rel).write_text(text, encoding="utf-8")
    assert kd.workspace_layout_problems(clean, clean / "rust", policy) == []


def test_a_member_that_is_a_link_to_another_directory_is_refused_by_the_gate_and_the_scanner(
    policy, scanner, tmp_path
):
    """``rust/ds-b`` a link (a symbolic link or, on Windows, a junction) to ``rust/ds-b-real``:
    cargo builds the target. The manifests are read for the link, and the source checker, given
    the directory, says so too, so the two sides agree."""
    repo = tmp_path / "repo"
    for rel, text in {
        "rust/Cargo.toml": _ws(["ds-a", "ds-b"]),
        **_tree("rust/ds-a", _crate("ds-a")),
        **_tree("rust/ds-b-real", _crate("ds-b", lib=_EVIL)),
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    if not _link(repo / "rust" / "ds-b-real", repo / "rust" / "ds-b"):
        pytest.skip("this account can make neither a symbolic link nor a junction")
    stub = {"crates": {"ds-a": {"role": "kernel"}}}
    problems = kd.workspace_layout_problems(repo, repo / "rust", stub)
    assert any(
        "workspace member 'ds-b'" in p and "rust/ds-b is a symbolic link or a junction" in p
        for p in problems
    ), problems
    if kd.find_cargo() is not None:
        assert _cargo_says(repo, tmp_path, plain=False) == "built"
        members = kd.workspace_members(kd.find_cargo(), repo / "rust")
        assert any(
            "the crate 'ds-b' is built from the directory rust/ds-b-real" in p
            for p in kd.member_problems(
                {**stub, "workspace_members": ["ds-a", "ds-b"]}, members, repo / "rust"
            )
        )
        raw = kd.local_packages(kd.find_cargo(), repo / "rust", locked=False)
        assert any(
            "symbolic link or a junction" in p
            for p in kd.local_package_problems(repo / "rust", raw)
        ), raw
    # The checker is handed the directory itself.
    rust = tmp_path / "rust"
    shutil.copytree(REPO / "rust" / "ds-store", tmp_path / "real-store")
    rust.mkdir()
    shutil.copy2(REPO / "rust" / "Cargo.toml", rust / "Cargo.toml")
    assert _link(tmp_path / "real-store", rust / "ds-store")
    reports, layout = kd.scan_crates(scanner, rust, ["ds-store"])
    assert any(
        p.startswith(".: is a symbolic link or a junction") for p in layout["ds-store"]
    ), layout
    shutil.copytree(REPO / "rust" / "ds-store", rust / "ds-plain")
    _, plain = kd.scan_crates(scanner, rust, ["ds-plain"])
    assert plain["ds-plain"] == [], plain


def test_the_layout_reading_is_part_of_check_and_stops_before_cargo(
    policy, scanner, tmp_path, monkeypatch
):
    repo = _mini_repo(tmp_path)
    _fake_cargo(monkeypatch, policy, repo)
    assert kd.check(repo, scanner=scanner) == []
    root = repo / "rust" / "Cargo.toml"
    _edit(root, '"ds-checks",', '"ds-checks-real",')
    (repo / "rust" / "ds-checks").rename(repo / "rust" / "ds-checks-real")
    problems = kd.check(repo, scanner=scanner)
    assert any(
        "workspace member 'ds-checks-real'" in p and "builds the crate 'ds-checks'" in p
        for p in problems
    ), problems


@needs_cargo
@pytest.mark.parametrize(
    "form_name",
    ["path_dependency_outside_rust", "path_dependency_in_a_target_table", "path_build_dependency"],
)
def test_cargo_metadata_names_a_path_crate_that_is_not_a_member_and_is_not_in_its_directory(
    form_name, tmp_path
):
    """The cargo half of the check, on its own: a path crate that no member list names (it is a
    dev- or build-dependency, found only by asking cargo) is reported with its directory and name.
    """
    files = next(f[1] for f in _FORMS if f[0] == form_name)
    repo = tmp_path / "repo"
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    packages = kd.local_packages(kd.find_cargo(), repo / "rust", locked=False)
    assert {name for name, _ in packages} == {"ds-a", "ds-evil"}, packages
    problems = kd.local_package_problems(repo / "rust", packages)
    assert len(problems) == 1 and problems[0].startswith(
        "the crate 'ds-evil' is built from the directory "
    ), problems
    assert "outside" in problems[0] and "not rust/ds-evil" in problems[0], problems


# --- every local crate compiled into a kernel crate or the shipped binary is scanned or named ----------
#
# DEF-76: ``ds-authority`` is a path dependency of ``ds-checks`` and ``ds-spool`` and had no entry in
# the policy, so a function appended to it was compiled into both and read by nothing.

_PLANTED = "ds-planted"
_PLANTED_EVIL = (
    'pub fn evil() { let _ = std::net::TcpStream::connect("1.2.3.4:80"); std::process::exit(3); }\n'
)
_GLUE_REASON = (
    "A crate planted by a test, glue: it uses std::net and std::process, and a reason says so."
)


def _plant_local_crate(repo: Path, link_from: str = "ds-checks") -> None:
    """A new workspace crate ``ds-planted`` that ``link_from`` depends on by path, with the
    policy told of the link (the workspace lists) and nothing else about the crate."""
    crate = repo / "rust" / _PLANTED
    (crate / "src").mkdir(parents=True)
    (crate / "src" / "lib.rs").write_text(_PLANTED_EVIL, encoding="utf-8")
    (crate / "Cargo.toml").write_text(
        f'[package]\nname = "{_PLANTED}"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8"
    )
    root = repo / "rust" / "Cargo.toml"
    _edit(root, 'members = ["ds-golden",', f'members = ["{_PLANTED}", "ds-golden",')
    manifest = repo / "rust" / link_from / "Cargo.toml"
    _edit(
        manifest,
        "[dependencies]\n",
        f'[dependencies]\n{_PLANTED} = {{ path = "../{_PLANTED}" }}\n',
    )
    policy_file = repo / kd.POLICY
    _edit(policy_file, "workspace_members: [", f"workspace_members: [{_PLANTED}, ")
    _edit(
        policy_file,
        "    workspace: [ds-authority, ds-native]\n"
        "    workspace_closure: [ds-authority, ds-events, ds-native, ds-store]\n",
        f"    workspace: [ds-authority, ds-native, {_PLANTED}]\n"
        f"    workspace_closure: [ds-authority, ds-events, ds-native, ds-store, {_PLANTED}]\n",
    )


def _name_planted(repo: Path, reason: str) -> None:
    _edit(repo / kd.POLICY, "unscanned:\n", f'unscanned:\n  {_PLANTED}:\n    "{reason}"\n')


@needs_cargo
def test_a_local_crate_in_a_kernel_closure_that_is_neither_scanned_nor_named_is_refused(
    tmp_path, monkeypatch, scanner
):
    """The gate, run on a copy of the repository in which ``ds-checks`` links a new crate
    ``ds-planted`` whose library opens a socket and exits the process: real cargo, real scanner.
    Unnamed it is refused by name, with the kernel crate and the shipped binary that compile it;
    named under ``unscanned`` with a reason the whole check passes."""
    monkeypatch.setenv("CARGO_NET_OFFLINE", "true")
    repo = _copy_workspace(tmp_path)
    assert kd.check(repo, locked=False, scanner=scanner) == []
    _plant_local_crate(repo)
    assert kd.check(repo, locked=False, scanner=scanner) == [
        f"{_PLANTED}: is compiled into ds-checks, ds-cli and is neither scanned (a `crates` entry "
        f"of {kd.POLICY_NAME}) nor named in `unscanned` with a reason: a local crate a kernel "
        f"crate or the shipped binary links is its code"
    ]
    _name_planted(repo, _GLUE_REASON)
    assert kd.check(repo, locked=False, scanner=scanner) == []


@needs_cargo
def test_an_unscanned_row_that_is_too_short_or_stale_fails_through_the_real_gate(
    tmp_path, monkeypatch, scanner
):
    monkeypatch.setenv("CARGO_NET_OFFLINE", "true")
    repo = _copy_workspace(tmp_path)
    _plant_local_crate(repo)
    _name_planted(repo, "glue")
    assert kd.check(repo, locked=False, scanner=scanner) == [
        f"{_PLANTED}: its `unscanned` reason is 4 characters, under {kd.MIN_REASON}; say why it "
        f"may use what it uses"
    ]
    # The reason mended, the link gone: the crate is still a member and no closure holds it.
    _edit(repo / kd.POLICY, '    "glue"\n', f'    "{_GLUE_REASON}"\n')
    _edit(
        repo / "rust" / "ds-checks" / "Cargo.toml",
        f'{_PLANTED} = {{ path = "../{_PLANTED}" }}\n',
        "",
    )
    _edit(
        repo / kd.POLICY,
        f"    workspace: [ds-authority, ds-native, {_PLANTED}]\n"
        f"    workspace_closure: [ds-authority, ds-events, ds-native, ds-store, {_PLANTED}]\n",
        "    workspace: [ds-authority, ds-native]\n"
        "    workspace_closure: [ds-authority, ds-events, ds-native, ds-store]\n",
    )
    assert kd.check(repo, locked=False, scanner=scanner) == [
        f"{_PLANTED}: `unscanned` in {kd.POLICY_NAME} names it, but no kernel crate or shipped "
        f"binary compiles it any more; remove it"
    ]
    # The crate deleted too: the row names a crate rust/ does not have.
    shutil.rmtree(repo / "rust" / _PLANTED)
    _edit(repo / "rust" / "Cargo.toml", f'"{_PLANTED}", ', "")
    _edit(repo / kd.POLICY, f"workspace_members: [{_PLANTED}, ", "workspace_members: [")
    assert kd.check(repo, locked=False, scanner=scanner) == [
        f"{_PLANTED}: `unscanned` in {kd.POLICY_NAME} names it, but rust/ has no such crate; "
        f"remove it"
    ]


def _unscanned_problems(policy: dict, mutate=None, observed: dict | None = None) -> list[str]:
    """``closure_problems`` of the policy as the closures of the real policy see it."""
    bad = copy.deepcopy(policy)
    if mutate:
        mutate(bad)
    members = {name: REPO / "rust" / name for name in policy["workspace_members"]}
    return kd.closure_problems(bad, observed or _closures_from(policy), members)


def test_the_real_policy_names_every_local_crate_the_kernel_and_the_binary_compile(policy):
    assert _unscanned_problems(policy) == []
    assert policy["shipped"] == ["ds-cli"]
    glue = sorted(policy["unscanned"])
    assert glue == [
        "ds-cli",
        "ds-cmds",
        "ds-doors",
        "ds-install",
        "ds-projections",
        "ds-queries",
    ]
    # ds-authority is compiled into two kernel crates, so it is scanned and not named as glue; the
    # crates nothing links (ds-analytics) and the test helper (ds-golden) are in no closure and
    # are in neither table: a row for either would be stale.
    assert "ds-authority" in policy["crates"] and "ds-authority" not in policy["unscanned"]
    local = set(policy["crates"]) | set(policy["unscanned"])
    assert set(policy["workspace_members"]) - local == {"ds-analytics", "ds-golden"}
    for crate, reason in policy["unscanned"].items():
        assert len(reason.strip()) >= kd.MIN_REASON, crate
    assert policy["crates"]["ds-authority"]["capabilities"] == {
        "src/artifacts.rs": ["fs"],
        "src/close_advisories.rs": ["fs"],
    }


def _production_text(path: Path) -> str:
    """A Rust source up to its ``#[cfg(test)]`` module."""
    return path.read_text(encoding="utf-8").split("#[cfg(test)]")[0]


def test_the_reasons_for_ds_doors_and_ds_cli_say_what_their_code_does(policy):
    """The verifier of DEF-76 showed two reasons the code contradicts: ds-doors was said to validate
    and emit while it also writes authority rows with its own SQL, and ds-cli was said to decide
    nothing that is a security decision while ``contain`` and ``egress`` choose the limits and the
    reach they hand to the scanned ds-native. A reason is the operator's statement and is not
    checked against the source by the gate; this reads the source and holds the words to it."""
    doors = "".join(
        _production_text(p) for p in sorted((REPO / "rust" / "ds-doors" / "src").glob("*.rs"))
    )
    found = _sql_writes(doors)
    written = set(found)
    assert {"business_work_orders", "business_tasks", "work_order_dependencies"} <= written, written
    reason = " ".join(policy["unscanned"]["ds-doors"].split())
    assert "write authority rows directly, beside the event and not through it" in reason
    for table in sorted(written):
        assert table in reason, f"ds-doors writes {table} with its own SQL and its reason is silent"
    statements = len(found)
    files = [
        p
        for p in sorted((REPO / "rust" / "ds-doors" / "src").glob("*.rs"))
        if _sql_writes(_production_text(p))
    ]
    assert len(files) == 11 and "in eleven source files" in reason, [f.name for f in files]
    assert f"{statements - found.count('ds_config')} of them on" in reason, statements
    assert (
        f"about {statements // 10 * 10} INSERT, UPDATE and DELETE statements" in reason
    ), statements
    assert "`UPDATE business_work_orders SET status = ?, closed_at = ?` in close.rs" in reason
    assert "UPDATE business_work_orders SET status = ?, closed_at = ?" in _production_text(
        REPO / "rust" / "ds-doors" / "src" / "close.rs"
    )

    cli = _production_text(REPO / "rust" / "ds-cli" / "src" / "main.rs")
    reason = " ".join(policy["unscanned"]["ds-cli"].split())
    assert "nothing it decides is a security decision" not in reason
    for code, words in (
        ("command.env_clear()", "clears the environment (env_clear)"),
        ("max_output_bytes: usize::MAX", "sets max_output_bytes to usize::MAX"),
        ('spec["memory_bytes"]', "memory_bytes limit"),
        ("std::process::Command::new(program)", "builds the std::process::Command"),
        ("allow_private,", "--allow-private"),
        ("bind,", "--bind"),
    ):
        assert code in cli, code
        assert words in reason, f"ds-cli does `{code}` and its reason does not say `{words}`"


def test_the_policy_and_the_document_say_what_the_shipped_list_is_read_from(policy):
    """No wording claims more than the gate reads: not "no more and no fewer" of one workflow
    line, and ``ds-analytics`` is named as compiled by CI and in no closure."""
    text = " ".join(re.sub(r"\n#\s?", " ", (REPO / kd.POLICY).read_text(encoding="utf-8")).split())
    doc = " ".join(
        (REPO / "docs/architecture/kernel-language-split.md").read_text(encoding="utf-8").split()
    )
    for name, said in (("policy", text), ("document", doc)):
        assert "no more and no fewer" not in said, name
        assert "`ds-analytics` is compiled and tested by the workspace-wide commands" in said, name
        assert "is in no closure of a kernel crate or of the shipped binary" in said, name
        assert "a builder other than cargo" in said or "a builder that is not cargo" in said, name
    assert "as every file under .github/workflows says (not only rust.yml)" in text
    assert "read from every file under `.github/workflows`" in doc
    assert "are compared with this list in both directions" in text
    assert "ds-analytics" not in policy["unscanned"] and "ds-analytics" not in policy["crates"]


def test_removing_ds_authority_from_the_policy_is_the_defect_and_is_refused(policy):
    """The state before DEF-76: ``ds-checks`` and ``ds-spool`` link ``ds-authority`` and the policy
    does not know it."""

    def drop(bad):
        del bad["crates"]["ds-authority"]

    (problem,) = _unscanned_problems(policy, drop)
    assert problem.startswith("ds-authority: is compiled into ds-checks, ds-cli, ds-spool and is")
    assert "neither scanned" in problem and "`unscanned`" in problem


def test_every_row_of_the_unscanned_table_is_held_to_what_the_closures_hold(policy):
    def row(crate, reason):
        def mutate(bad):
            bad["unscanned"][crate] = reason

        return mutate

    # A glue crate with no row is refused, whichever glue crate it is.
    for crate in policy["unscanned"]:

        def drop(bad, crate=crate):
            del bad["unscanned"][crate]

        (problem,) = _unscanned_problems(policy, drop)
        assert problem.startswith(f"{crate}: is compiled into ds-cli") and "neither" in problem
    long = "x" * kd.MIN_REASON
    # A row for a crate nothing links, one rust/ does not have, one that is also scanned.
    (stale,) = _unscanned_problems(policy, row("ds-analytics", long))
    assert stale.startswith("ds-analytics:") and "compiles it any more; remove it" in stale
    (ghost,) = _unscanned_problems(policy, row("ds-ghost", long))
    assert ghost.startswith("ds-ghost:") and "rust/ has no such crate" in ghost
    (both,) = _unscanned_problems(policy, row("ds-store", long))
    assert both.startswith("ds-store: is in `unscanned` and in `crates`")
    # The reason must be text that says something.
    # Padding is not a reason: the length is of the text, so spaces, tabs and newlines around four
    # letters do not make 40 characters.
    padded = (" " * 60 + "glue", "glue" + " " * 60, "\n" * 30 + "glue" + "\t" * 30, " " * 45)
    for empty in ("", "   ", None, 5, ["why"], "glue", "x" * (kd.MIN_REASON - 1), *padded):
        problems = _unscanned_problems(policy, row("ds-cli", empty))
        assert len(problems) == 1 and problems[0].startswith("ds-cli: its `unscanned` reason"), (
            empty,
            problems,
        )
        if isinstance(empty, str):  # the count it reports is the stripped one
            assert f"reason is {len(empty.strip())} characters" in problems[0], problems
    assert _unscanned_problems(policy, row("ds-cli", long)) == []
    # A shape that is not a table, or a list that is not names.
    for key, value in (("unscanned", ["ds-cli"]), ("shipped", "ds-cli"), ("shipped", [5])):
        problems = _unscanned_problems(policy, lambda bad, k=key, v=value: bad.update({k: v}))
        assert any(f"`{key}` in {kd.POLICY_NAME} is not" in p for p in problems), (key, problems)
    (absent,) = _unscanned_problems(
        policy, lambda bad: bad.update(shipped=["ds-cli", "ds-nowhere"])
    )[:1]
    assert "names 'ds-nowhere', which rust/ does not have" in absent


def test_a_local_crate_only_another_platform_reaches_is_refused_like_the_rest(policy):
    """A dependency declared for ``cfg(target_os = "freebsd")`` is in the every-target closure and
    in no shipped one."""
    observed = _closures_from(policy)
    observed["ds-store"]["every_target"]["workspace_closure"].add("ds-freebsd-only")
    members = {n: REPO / "rust" / n for n in policy["workspace_members"] + ["ds-freebsd-only"]}
    (problem,) = kd.closure_problems(policy, observed, members)
    assert problem.startswith("ds-freebsd-only: is compiled into ds-store and is neither scanned")


def _real_shipped_problems(policy: dict) -> list[str]:
    return kd.shipped_problems(
        policy["shipped"],
        kd._workflow_texts(REPO),
        REPO,
        sorted(policy["workspace_members"]),
        policy["other_workspaces"],
        policy["unread_steps"],
    )


def test_the_shipped_crates_are_the_ones_the_workflows_compile_for_release(policy):
    """Every file under .github/workflows is read: rust.yml builds ``ds-cli`` for release, and
    kernel-spark.yml builds in the workspace of its own that the policy names."""
    assert _real_shipped_problems(policy) == []
    texts = kd._workflow_texts(REPO)
    assert sorted(texts) == [
        f".github/workflows/{n}" for n in ("ci.yml", "kernel-spark.yml", "release.yml", "rust.yml")
    ]
    built, reached, refused = kd_workflow.cargo_builds(
        texts,
        REPO,
        sorted(policy["workspace_members"]),
        sorted(policy["other_workspaces"]),
        sorted(policy["unread_steps"]),
    )
    assert sorted(built) == ["ds-cli"] and refused == []
    assert reached == {"rust/ds-kernel-spark"}
    want = "cargo build --release -p ds-cli"
    flow = texts[kd.WORKFLOW_NAME]
    assert want in flow
    # Both directions, through the real files.
    other = dict(texts, **{kd.WORKFLOW_NAME: flow.replace(want, want + " -p ds-doors")})
    (extra,) = kd.shipped_problems(
        policy["shipped"],
        other,
        REPO,
        sorted(policy["workspace_members"]),
        policy["other_workspaces"],
        policy["unread_steps"],
    )
    assert "compiles `ds-doors` with a release profile" in extra and kd.WORKFLOW_NAME in extra
    gone = dict(texts, **{kd.WORKFLOW_NAME: flow.replace(want, "cargo build -p ds-cli")})
    (missing,) = kd.shipped_problems(
        policy["shipped"],
        gone,
        REPO,
        sorted(policy["workspace_members"]),
        policy["other_workspaces"],
        policy["unread_steps"],
    )
    assert "names 'ds-cli', which no workflow" in missing
    # A commented line is not a build.
    commented = dict(texts, **{kd.WORKFLOW_NAME: flow.replace(want, "# " + want)})
    assert kd.shipped_problems(
        policy["shipped"],
        commented,
        REPO,
        sorted(policy["workspace_members"]),
        policy["other_workspaces"],
        policy["unread_steps"],
    ) == [missing]
    # And an empty list is refused for what the workflow builds.
    (unnamed,) = kd.shipped_problems(
        None,
        texts,
        REPO,
        sorted(policy["workspace_members"]),
        policy["other_workspaces"],
        policy["unread_steps"],
    )
    assert unnamed == (
        f"{kd.WORKFLOW_NAME}: job 'ds-store' step 13 (Release build) compiles `ds-cli` with a "
        f"release profile, which `shipped` in {kd.POLICY_NAME} does not name: what is compiled "
        f"into the binary is held to the policy"
    )


# The table below runs on a small tree: a virtual workspace `rust/` of ds-cli, ds-new and ds-store,
# a second workspace `other/ws`, and a package that is in no workspace.


def _cargo_tree(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    manifests = {
        "rust/Cargo.toml": '[workspace]\nmembers = ["ds-cli", "ds-new", "ds-store"]\n',
        "rust/ds-cli/Cargo.toml": '[package]\nname = "ds-cli"\nversion = "0.1.0"\n',
        "rust/ds-new/Cargo.toml": '[package]\nname = "ds-new"\nversion = "0.1.0"\n',
        "rust/ds-store/Cargo.toml": '[package]\nname = "ds-store"\nversion = "0.1.0"\n',
        "other/ws/Cargo.toml": '[package]\nname = "ws"\nversion = "0.1.0"\n[workspace]\n',
        "loose/Cargo.toml": '[package]\nname = "loose"\nversion = "0.1.0"\n',
    }
    for rel, text in manifests.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


_MEMBERS = ["ds-cli", "ds-new", "ds-store"]
_ALL = set(_MEMBERS)


def _workflow(script: str, directory: str | None = None, **step) -> str:
    """A workflow whose one step runs ``script`` (``directory`` is the step's working-directory)."""
    step = {"name": "build", "shell": "bash", "run": script, **step}
    if directory is not None:
        step["working-directory"] = directory
    return yaml.safe_dump(
        {"on": "push", "jobs": {"j": {"runs-on": "ubuntu-latest", "steps": [step]}}}
    )


def _built(tmp_path: Path, script: str, directory: str | None = None):
    """``(packages compiled for release, problems)`` of one script, as the gate reads it."""
    built, reached, problems = kd_workflow.cargo_builds(
        {"w.yml": _workflow(script, directory)}, _cargo_tree(tmp_path), _MEMBERS, ["other/ws"]
    )
    return set(built), problems


# A new binary crate, ``ds-new``, built for release. Every spelling the verifier of DEF-76 named
# left the old reader (one regex for ``cargo build ... --release`` and ``-p X``) silent.
_RELEASE_OF_NEW = [
    ("cargo build --release -p ds-new", "rust"),
    ("cargo build -r -p ds-new", "rust"),
    ("cargo build --package ds-new --release", "rust"),
    ("cargo build --package=ds-new --release", "rust"),
    ("cargo build --profile release -p ds-new", "rust"),
    ("cargo build --profile=release -p ds-new", "rust"),
    ("cargo build --profile release-lto -p ds-new", "rust"),
    ("cargo build --release -p=ds-new", "rust"),
    ("cargo build --release -pds-new", "rust"),
    ("cargo build -rp ds-new", "rust"),
    ("cargo install --path ds-new", "rust"),
    ("cargo install --locked --path rust/ds-new", None),
    ("cargo install --path ds-new --debug", "rust-NOT"),
    ("cargo run --release -p ds-new", "rust"),
    ("cargo run -r -p ds-new -- --flag", "rust"),
    ("cargo rustc --release -p ds-new -- -C opt-level=3", "rust"),
    ("cargo +stable build --release -p ds-new", "rust"),
    ("cargo  build   --release  -p  ds-new", "rust"),
    ("cargo build --release \\\n  -p ds-new", "rust"),
    ("cargo build \\\n  --release \\\n  --locked \\\n  -p ds-new", "rust"),
    ("env CARGO_TERM_COLOR=never cargo build --release -p ds-new", "rust"),
    ("rustup run stable cargo build --release -p ds-new", "rust"),
    ("bash -c 'cargo build --release -p ds-new'", "rust"),
    ('sh -c "cargo build --release -p ds-new"', "rust"),
    ("cargo build --release -p ds-new 2>&1 | tee build.log", "rust"),
    ('cargo build --release -p ds-new > "$LOG"', "rust"),
    ('cargo build --release -p ds-new >> "$GITHUB_STEP_SUMMARY" 2>&1', "rust"),
    ("cargo fetch && cargo build --release -p ds-new", "rust"),
    ("cargo.exe build --release -p ds-new", "rust"),
    ("/home/runner/.cargo/bin/cargo build --release -p ds-new", "rust"),
    ("cargo build --release", "rust/ds-new"),
    ("cargo build --release --manifest-path rust/ds-new/Cargo.toml", None),
    ("cargo build --release --manifest-path=ds-new/Cargo.toml", "rust"),
]


@pytest.mark.parametrize("script, directory", _RELEASE_OF_NEW)
def test_every_spelling_of_a_release_build_of_a_new_crate_is_read(tmp_path, script, directory):
    """The package a release build names is found whatever the spelling, and a build that is not
    for release names none (``--debug`` on ``install``)."""
    packages, problems = _built(
        tmp_path, script, directory.removesuffix("-NOT") if directory else None
    )
    assert problems == [], problems
    assert packages == (set() if (directory or "").endswith("-NOT") else {"ds-new"}), script


_BUILDS_MORE_THAN_ONE = [
    ("cargo build --release -p ds-cli -p ds-new", "rust", {"ds-cli", "ds-new"}),
    ("cargo build --release --workspace", "rust", _ALL),
    ("cargo build --release --all", "rust", _ALL),
    ("cargo build --release --workspace --exclude ds-store", "rust", {"ds-cli", "ds-new"}),
    ("cargo build --release", "rust", _ALL),  # the root is virtual: every member
    # `--workspace` in a member's directory is every member; without it, that member alone.
    ("cargo build --release --workspace", "rust/ds-new", _ALL),
    ("cargo build --release --all", "rust/ds-new", _ALL),
    ("cargo build --release --workspace --bin ds-new", "rust", _ALL),
    ("cargo build --release --all --exclude ds-store", "rust/ds-new", {"ds-cli", "ds-new"}),
    ("cargo build --release", "rust/ds-new", {"ds-new"}),
    ("cargo build -r", "rust", _ALL),
    (
        "cargo build --profile release",
        None,
        set(),
    ),  # ... in the repository root: no workspace there
    (
        "cargo build --release -p ds-new && cargo build --release -p ds-cli",
        "rust",
        {"ds-cli", "ds-new"},
    ),
    (
        "cargo build --release -p ds-store; cargo build --release -p ds-new",
        "rust",
        {"ds-store", "ds-new"},
    ),
    ("if true; then cargo build --release -p ds-new; fi", "rust", {"ds-new"}),
]


@pytest.mark.parametrize("script, directory, want", _BUILDS_MORE_THAN_ONE)
def test_a_release_build_of_a_workspace_names_every_member_it_compiles(
    tmp_path, script, directory, want
):
    packages, problems = _built(tmp_path, script, directory)
    if directory is None:  # the root of the repository holds no Cargo.toml
        assert len(problems) == 1 and "no Cargo.toml is at or above `.`" in problems[0], problems
        return
    assert problems == [] and packages == want, (packages, problems)


# Commands that are not a release build of a binary of this repository: read, and compile nothing
# for release.
_NOT_RELEASE = [
    "cargo build -p ds-new",
    "cargo build --locked --frozen --offline -p ds-store -p ds-new",
    "cargo build --profile dev -p ds-new",
    "cargo build --profile=test -p ds-new",
    "cargo run -p ds-new",
    "cargo rustc -p ds-new -- --emit=mir",
    "cargo install --path ds-new --debug",
    "cargo test --release --workspace",
    "cargo test --all-targets -- --nocapture 2>&1 | tee test.log",
    "cargo clippy --release -p ds-new -- -D warnings",
    "cargo check --release --workspace",
    "cargo fmt --check",
    "cargo fetch --locked",
    "cargo tree -p ds-new",
    "cargo metadata --format-version 1",
    "cargo install cargo-audit",
    "DS_GOLDEN=check cargo test -p ds-new --release",
    "echo built; # cargo build --release -p ds-new",
    "# cargo build --release -p ds-new",
    "echo cargo",
]


@pytest.mark.parametrize("script", _NOT_RELEASE)
def test_a_command_that_is_not_a_release_build_names_no_shipped_crate(tmp_path, script):
    packages, problems = _built(tmp_path, script, "rust")
    if script == "echo cargo":  # the bare word is a cargo with no subcommand: refused, not skipped
        assert len(problems) == 1 and "it has no subcommand" in problems[0], problems
        return
    assert problems == [] and packages == set(), (script, packages, problems)


# What the reader does not know is refused with the sentence that says so.
_REFUSED = [
    ('cargo build --release -p "$CRATE"', "is a variable or a substitution"),
    ("cargo build --release -p ${{ matrix.crate }}", "is a variable or a substitution"),
    ("cargo build --release -p 'ds-*'", "is not one plain crate name"),
    ("cargo build --release -p ds-new@0.1.0", "is not one plain crate name"),
    ("cargo build --release $FLAGS", "is a variable or a substitution"),
    ("cargo build --release --config build.rustflags=[]", "can change what is built"),
    ("cargo build --release -Zunstable-options", "can change what is built"),
    ("cargo $SUB --release -p ds-new", "is not a word the gate reads"),
    ("$CARGO build --release -p ds-new", "cargo is run through a variable"),
    ("${CARGO} build --release -p ds-new", "cargo is run through a variable"),
    ("cargo build --release --bin ds-new", "names a target (`--bin`, `--lib`...) and no package"),
    ("cargo nextest run", "neither a build nor a command the gate sets aside"),
    ("cargo zigbuild --release -p ds-new", "neither a build nor a command the gate sets aside"),
    (
        "cargo install --git https://example.invalid/x",
        "can change what is built or where it comes from",
    ),
    ("cargo install", "names neither a crate nor `--path`"),
    ("cargo -Z unstable-options build --release -p ds-new", "before the subcommand is not a form"),
    ("echo don't && cargo build --release -p ds-new", "an unclosed quote"),
    ("cd ds-new && cargo build --release", "changes directory"),
    ("pushd ds-new; cargo build --release; popd", "changes directory"),
    ("cargo build --release -p", "has no value"),
    ("cargo build --release --manifest-path ../x/Cargo.toml", "is not a plain directory"),
    ("cargo build --release --manifest-path ds-new/Other.toml", "does not name a Cargo.toml"),
    ("cargo install --path ../loose", "is not a plain directory"),
    ("cargo install --path ds-missing", "has no Cargo.toml with a [package] name"),
]


@pytest.mark.parametrize("script, why", _REFUSED)
def test_a_cargo_command_the_reader_does_not_know_is_refused_not_skipped(tmp_path, script, why):
    packages, problems = _built(tmp_path, script, "rust")
    assert packages == set(), (script, packages)
    assert len(problems) == 1, (script, problems)
    assert (
        "is a cargo command the gate does not read" in problems[0] and why in problems[0]
    ), problems


# --- DEF-82: what stands where the word `cargo` should be --------------------------------------
#
# The reader finds the word `cargo`. A command whose first word is a variable, an expression or a
# substitution never shows it, and neither does a script or a tool that runs it for the step.

_DYNAMIC_COMMANDS = [
    # the command name in a variable (only one literally named CARGO was refused)
    "C=cargo; $C build --release -p ds-new",
    'C=cargo\n"$C" build --release -p ds-new',
    "C=cargo; ${C} build --release -p ds-new",
    'C=cargo; "${C}" build --release -p ds-new',
    "C=cargo\n$C build --release --manifest-path rust/Cargo.toml",
    "env C=cargo sh -c '$C build --release -p ds-new'",
    # the whole command in an expression or a variable
    "${{ matrix.cmd }}",
    "${{ env.CMD }}",
    "$CMD",
    '"$CMD"',
    'bash -c "$CMD"',
    "sh -c '$CMD'",
    "bash -ec '$CMD'",
    'bash --norc -c "$CMD"',
    "echo start\n${{ matrix.cmd }}",
    "true && $CMD",
    "if $CMD; then echo ok; fi",
    "! $CMD",
    "while $CMD; do :; done",
    "eval $CMD",
    'eval "$CMD"',
    # the command after a wrapper
    "env FOO=1 $C build",
    "rustup run stable $C build --release -p ds-new",
    "xargs $C",
    "xargs -n 1 $C",
    "sudo -u runner $C build",
    "timeout 60 $C build",
    "time $C build",
    "nohup $C build &",
    # a backtick or a substitution
    "`echo cargo` build --release -p ds-new",
    "$(echo cargo) build --release -p ds-new",
    'eval "$(echo cargo) build --release -p ds-new"',
    # a glob
    "car* build --release -p ds-new",
    "c?rgo build --release -p ds-new",
    "{cargo,x} build --release -p ds-new",
    "[c]argo build --release -p ds-new",
]


@pytest.mark.parametrize("script", _DYNAMIC_COMMANDS)
def test_a_cargo_command_word_in_a_variable_an_expression_or_a_backtick_is_refused(
    tmp_path, script
):
    """``C=cargo; $C build --release -p ds-new`` and ``run: ${{ matrix.cmd }}`` passed the gate: the
    script never contains the word cargo. The first word of every command is read, and one that
    the shell or GitHub turns into something else is refused, in every step and not only in one
    that mentions cargo."""
    packages, problems = _built(tmp_path, script, "rust")
    assert packages == set(), (script, packages)
    assert any("is a variable, an expression or a substitution" in p for p in problems), (
        script,
        problems,
    )
    # And through the gate as `check` calls it: a refusal is a failure, with the file and the step.
    texts = {".github/workflows/w.yml": _workflow(script, "rust")}
    refused = kd.shipped_problems([], texts, _cargo_tree(tmp_path / "again"), _MEMBERS, {}, {})
    assert any(
        p.startswith(".github/workflows/w.yml: job 'j' step 1 (build)") for p in refused
    ), refused


_PLAIN_COMMANDS = [
    'echo "$HOME" >> "$GITHUB_ENV"',
    'VER="$INPUT_VERSION"\nif ! [[ "$VER" =~ ^[0-9]+$ ]]; then\n  exit 1\nfi',
    'for b in "$D"/*/bin; do PATH="$b:$PATH"; done',
    'bin="$PWD/target/release/ds-rs"\nif [ ! -f "$bin" ]; then bin="$bin.exe"; fi',
    'if command -v cygpath >/dev/null; then bin="$(cygpath -w "$bin")"; fi',
    'echo "SDKROOT=$(xcrun --show-sdk-path)" >> "$GITHUB_ENV"',
    'git commit -am "chore: ${{ steps.v.outputs.version }}"',
    "DS_GOLDEN=check cargo test -p ds-new --release",
    "python -m pytest -m install_check tests -q",
    "rustup toolchain install stable --profile minimal",
    "$HOME/.cargo/bin/cargo build -p ds-new",  # a variable in the directory of cargo is cargo
    "cp target/release/x y; wc -c y",
    'if grep -q "^skipped:" test.log; then exit 1; fi',
    'bash -c "echo $X"',
    'eval "echo $X"',
    "uname -srm; gcc --version",
    "case $X in a) echo a ;; esac",
    "while read -r line; do echo $line; done < list.txt",
]


@pytest.mark.parametrize("script", _PLAIN_COMMANDS)
def test_a_variable_that_is_not_the_command_word_is_not_refused(tmp_path, script):
    """The command-word rule must not refuse what the real workflows write."""
    assert _built(tmp_path, script, "rust") == (set(), []), script


def _read(tmp_path: Path, doc: dict, unread=()):
    return kd_workflow.read_workflows(
        {"w.yml": yaml.safe_dump(doc)}, _cargo_tree(tmp_path), _MEMBERS, ["other/ws"], unread
    )


def _one_step(**step) -> dict:
    return {"on": "push", "jobs": {"j": {"runs-on": "ubuntu-latest", "steps": [step]}}}


# What runs a step the reader cannot read, and the name the policy would give it.
_UNREAD_RUNS = [
    ("bash build.sh", "build.sh"),
    ("bash -e build.sh", "build.sh"),
    ("sh ./scripts/build.sh --release", "./scripts/build.sh"),
    ("./build.sh", "./build.sh"),
    ("kernel/spark/build.sh all", "kernel/spark/build.sh"),
    ("bash -c ./build.sh", "./build.sh"),
    ("source env.sh", "env.sh"),
    (". ./env.sh", "./env.sh"),
    ("python tools/release.py", "tools/release.py"),
    ("python -I tools/release.py --flag", "tools/release.py"),
    ("pwsh -File build.ps1", "build.ps1"),
    ("build.cmd", "build.cmd"),  # a Windows runner runs a file of the directory by its name
    ("build.bat /release", "build.bat"),
    ("make release", "make"),
    ("make", "make"),
    ("gmake -C rust", "gmake"),
    ("just build", "just"),
    ("cross build --release --target x86_64-unknown-linux-musl", "cross"),
    ("cargo-zigbuild zigbuild --release", "cargo-zigbuild"),
    ("maturin build --release", "maturin"),
    ("npm run build", "npm run"),
    ("pnpm exec tool", "pnpm exec"),
    ("npx tool", "npx"),
    ("docker run --rm img build", "docker"),
    ("echo x | bash", "bash"),
    ("timeout 60 ./x.sh", "./x.sh"),
    ("sudo -u runner make", "make"),
    ("xargs make", "make"),
    ("env FOO=1 make", "make"),
    ("if ./x.sh; then echo ok; fi", "./x.sh"),
    ("iex $x", "iex"),
]


@pytest.mark.parametrize("script, key", _UNREAD_RUNS)
def test_a_step_that_runs_a_script_or_a_tool_is_refused_unless_the_policy_names_it(
    tmp_path, script, key
):
    """``bash build.sh``, ``make``, ``just``, ``npm run`` and ``cargo-zigbuild`` can build a binary
    with no ``cargo`` in the step. Each is refused by the name the policy would give it, passes
    when that name is in ``unread_steps`` and not when another is."""
    step = {"shell": "bash", "run": script, "working-directory": "rust"}
    doc = _one_step(**step)
    built, _, problems, named = _read(tmp_path, doc)
    assert built == {} and named == set()
    (problem,) = problems
    assert f"runs `{key}`" in problem and "`unread_steps`" in problem, problem
    _, _, problems, named = _read(tmp_path, doc, [key])
    assert problems == [] and named == {key}, (problems, named)
    assert len(_read(tmp_path, doc, ["not-this"])[2]) == 1


def test_an_action_a_reusable_workflow_and_a_shell_the_reader_does_not_know_are_refused(tmp_path):
    hash40 = "11d5960a326750d5838078e36cf38b85af677262"
    actions = [
        (f"actions/checkout@{hash40}", "actions/checkout"),
        ("./.github/actions/build", "./.github/actions/build"),
        ("taiki-e/upload-rust-binary-action@v1", "taiki-e/upload-rust-binary-action"),
        ("some/org/sub/action@v1", "some/org/sub/action"),
        ("docker://rust:1", "docker://rust:1"),
    ]
    for uses, key in actions:
        doc = _one_step(uses=uses)
        (problem,) = _read(tmp_path, doc)[2]
        assert f"runs `{key}` (an action)" in problem, problem
        assert _read(tmp_path, doc, [key])[2] == []
    # A reusable workflow is a job that is a `uses`, and has no steps at all.
    flow = {"on": "push", "jobs": {"b": {"uses": "org/repo/.github/workflows/build.yml@main"}}}
    key = "org/repo/.github/workflows/build.yml"
    (problem,) = _read(tmp_path, flow)[2]
    assert "job 'b'" in problem and f"runs `{key}` (a reusable workflow)" in problem, problem
    assert _read(tmp_path, flow, [key])[2] == []
    # A step in a language that is not shell, or a shell nothing says.
    for shell in ("python", "${{ matrix.shell }}", "ruby {0}"):
        doc = _one_step(**{"shell": shell, "run": "print(1)"})
        (problem,) = _read(tmp_path, doc)[2]
        assert f"shell: {shell.split()[0]}" in problem, (shell, problem)
    for shell in ("bash", "sh -e {0}", "pwsh", "powershell", "cmd"):
        assert _read(tmp_path, _one_step(**{"shell": shell, "run": "echo hello"}))[2] == [], shell
    # An action named like cargo stays refused, named or not: it is cargo, run unread.
    doc = _one_step(uses="actions-rs/cargo@v1")
    (problem,) = _read(tmp_path, doc, ["actions-rs/cargo"])[2]
    assert "runs the action `actions-rs/cargo@v1`, which runs cargo" in problem
    # A `run` that is not text is not read, so it is refused.
    for value in (5, ["cargo build"], {"a": "b"}):
        (problem,) = _read(tmp_path, _one_step(run=value))[2]
        assert "`run` is not text" in problem
    assert _read(tmp_path, _one_step(run=None))[2] == []  # `run: # just a comment` runs nothing


def test_the_unread_steps_table_is_held_to_what_the_workflows_run(policy):
    members = sorted(policy["workspace_members"])
    texts = kd._workflow_texts(REPO)
    table = policy["unread_steps"]
    assert sorted(table) == [
        "Swatinem/rust-cache",
        "actions/cache",
        "actions/checkout",
        "actions/setup-python",
        "kernel/spark/build.sh",
        "kernel/spark/check_no_escapes.py",
        "kernel/spark/fetch_toolchain.sh",
    ]

    def ask(rows):
        return kd.shipped_problems(
            policy["shipped"], texts, REPO, members, policy["other_workspaces"], rows
        )

    assert ask(table) == []
    reading = kd_workflow.read_workflows(
        texts, REPO, members, sorted(policy["other_workspaces"]), sorted(table)
    )
    assert reading.named == set(table) and reading.problems == []
    # Every row is needed: with one missing, the steps that run it are refused, by its name.
    for name in sorted(table):
        problems = ask({k: v for k, v in table.items() if k != name})
        assert problems and all(f"runs `{name}`" in p for p in problems), (name, problems)
    # No table at all refuses every one of them.
    assert len(ask(None)) >= len(table)
    # A row no step runs is stale, and so is one for a name that is spelled differently.
    long = "x" * kd.MIN_REASON
    for ghost in ("make", "actions/checkout@v4", "kernel/spark/build.sh "):
        (stale,) = ask({**table, ghost: long})
        assert stale.startswith(f"{ghost}: `unread_steps`") and "remove it" in stale, stale
    # A reason must be text that says something.
    for bad in ("", "   ", None, 5, ["why"], "glue", "x" * (kd.MIN_REASON - 1), " " * 60 + "glue"):
        (problem,) = ask({**table, "actions/cache": bad})
        assert problem.startswith("actions/cache: its `unread_steps` reason is not text"), problem
    # A table that is not a table.
    (shape,) = [p for p in ask(["actions/checkout"]) if "is not a table of name to reason" in p]
    assert f"`unread_steps` in {kd.POLICY_NAME}" in shape


_HARMLESS_CARGO = [
    "cargo --version",
    "cargo -V",
    "cargo --list",
    "cargo --help",
    "cargo -h",
    "cargo +stable --version",
    "cargo --locked --version",
    "which cargo",
    "type cargo",
    "command -v cargo",
    "command -V cargo",
    "which cargo cargo-audit",
]


@pytest.mark.parametrize("script", _HARMLESS_CARGO)
def test_a_command_that_only_names_or_prints_the_version_of_cargo_is_not_a_cargo_build(
    tmp_path, script
):
    assert _built(tmp_path, script, "rust") == (set(), []), script
    # It hides nothing: a build on the next line is still read.
    packages, problems = _built(tmp_path, script + "\ncargo build --release -p ds-new", "rust")
    assert problems == [] and packages == {"ds-new"}, (script, problems)


def test_a_yaml_merge_key_is_read_and_a_duplicate_key_is_still_refused(tmp_path):
    """``<<: *anchor`` made the loader fail, so a workflow that used one was refused whole."""
    root = _cargo_tree(tmp_path)
    merged = (
        "x-build: &build\n"
        "  shell: bash\n"
        "  run: cargo build --release -p ds-new\n"
        "jobs:\n"
        "  j:\n"
        "    runs-on: x\n"
        "    steps:\n"
        "      - <<: *build\n"
        "        working-directory: rust\n"
    )
    built, _, problems = kd_workflow.cargo_builds({"w.yml": merged}, root, _MEMBERS, [])
    assert problems == [] and set(built) == {"ds-new"}
    # What the merged mapping says is read as it is: an explicit key beats the merged one, so
    # the step below runs `cargo test`, not the build it was merged from.
    overridden = merged.replace(
        "        working-directory: rust\n",
        "        working-directory: rust\n        run: cargo test\n",
    )
    built, _, problems = kd_workflow.cargo_builds({"w.yml": overridden}, root, _MEMBERS, [])
    assert problems == [] and built == {}
    # The key twice in one mapping is still refused, merge key or not.
    twice = merged.replace(
        "        working-directory: rust\n",
        "        working-directory: rust\n        run: cargo test\n        run: cargo test\n",
    )
    (problem,) = kd_workflow.cargo_builds({"w.yml": twice}, root, _MEMBERS, [])[2]
    assert "not valid YAML" in problem and "appears twice" in problem, problem
    # The pinned workflow is read by the same loader.
    assert (
        "appears twice"
        in kd_workflow.workflow_problems(
            twice, ["ds-store"], ["x86_64-unknown-linux-gnu"], "j", []
        )[0]
    )


# What a Rust source says when it writes to the authority with SQL of its own. The policy's reason
# for ds-doors is held to this reading. It is a reading of text, and its limit is stated: a statement
# assembled from pieces of text (`+`, `push_str`, `concat!`), or from a table name that is not in the
# same string literal as the keyword, is reported with the table `?` when the keyword stands alone
# and is not seen when it does not.
_SQL_TABLE = r"([A-Za-z_][\w.]*|\{[^{}]*\})"
_SQL_WRITE = re.compile(
    rf"\b(?:INSERT(?: OR \w+)? INTO|REPLACE INTO|DELETE FROM)\b ?{_SQL_TABLE}?"
    rf"|\bUPDATE(?: OR \w+)? {_SQL_TABLE} SET\b",
    re.IGNORECASE,
)


def _sql_writes(text: str) -> list[str]:
    """The table of every INSERT, REPLACE, UPDATE and DELETE statement in Rust source text, in the
    order they stand: upper or lower case, a line break or a ``\\n`` escape or a ``\\`` continuation
    between the words, ``INSERT OR REPLACE``, a bare ``REPLACE INTO``, and a statement built with
    ``format!`` (its table is the placeholder, ``{}`` or ``{name}``). Comments are not code."""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"//[^\n]*", " ", text)
    text = re.sub(r"\\\r?\n\s*", " ", text)  # a string literal continued on the next line
    text = re.sub(r"\\[nrt]", " ", text)  # an escape inside the literal
    return [a or b or "?" for a, b in _SQL_WRITE.findall(" ".join(text.split()))]


_SQL_SPELLINGS = [
    ('"INSERT INTO t (a) VALUES (?)"', ["t"]),
    ('"insert into t (a) values (?)"', ["t"]),
    ('"Insert Into t (a)"', ["t"]),
    (r'"INSERT\nINTO t (a)"', ["t"]),
    ('"INSERT\n    INTO t (a)"', ["t"]),
    ('"INSERT \\\n      INTO t (a)"', ["t"]),
    ('"INSERT INTO \\\n      t (a)"', ["t"]),
    ('"INSERT OR REPLACE INTO t (a)"', ["t"]),
    ('"insert or ignore into t (a)"', ["t"]),
    ('"REPLACE INTO t (a)"', ["t"]),
    ('"replace into t (a)"', ["t"]),
    ('"UPDATE t SET a = ?"', ["t"]),
    ('"update t set a = ?"', ["t"]),
    ('"UPDATE t \\\n      SET a = ?"', ["t"]),
    (r'"UPDATE\n  t SET a = 1"', ["t"]),
    ('"UPDATE OR ROLLBACK t SET a = 1"', ["t"]),
    ('"DELETE FROM t WHERE x = ?"', ["t"]),
    (r'"delete\nfrom t"', ["t"]),
    ('format!("INSERT INTO {table} (a) VALUES (?)")', ["{table}"]),
    ('format!("UPDATE {} SET a = ?", name)', ["{}"]),
    ('format!("delete from {t} where x = ?")', ["{t}"]),
    ('"INSERT INTO " + name', ["?"]),
    ('"INSERT INTO a (x) VALUES (1); update b set y = 2; DELETE FROM c"', ["a", "b", "c"]),
    # not writes
    ('"SELECT * FROM t WHERE a = 1"', []),
    ("// INSERT INTO t is what this does", []),
    ("/* update t set a = 1 */ let x = 1;", []),
    ("/// DELETE FROM t\nfn f() {}", []),
    ("v.insert(0, x); let update = 1;", []),
]


@pytest.mark.parametrize("source, tables", _SQL_SPELLINGS)
def test_the_sql_write_reader_sees_case_line_breaks_and_format_strings(source, tables):
    """The reader behind the reasons of ds-doors read one upper-case spelling on one line."""
    assert _sql_writes(source) == tables, source


def test_the_workspace_a_build_runs_in_is_read_from_the_directory(tmp_path):
    """A build in a workspace other than ``rust/`` is named in the policy or refused, and the
    step's directory, the job's and the workflow's all count."""
    root = _cargo_tree(tmp_path)
    members, other = _MEMBERS, ["other/ws"]
    named = kd_workflow.cargo_builds(
        {"w.yml": _workflow("cargo build --release --locked", "other/ws")}, root, members, other
    )
    assert named == ({}, {"other/ws"}, [])
    unnamed = kd_workflow.cargo_builds(
        {"w.yml": _workflow("cargo build --release", "other/ws")}, root, members, []
    )
    (problem,) = unnamed[2]
    assert (
        "builds in the cargo workspace `other/ws`, which is not rust/ and which `other_workspaces`"
        in problem
    )
    # A package that is in no workspace is its own root, and is refused like the other.
    (loose,) = kd_workflow.cargo_builds(
        {"w.yml": _workflow("cargo run --release", "loose")}, root, members, other
    )[2]
    assert "cargo workspace `loose`" in loose
    # A directory that is not plain, or outside the repository.
    for bad in ("..", "../x", "/abs", "rust/${{ matrix.d }}", "rust/*"):
        (problem,) = kd_workflow.cargo_builds(
            {"w.yml": _workflow("cargo build --release -p ds-new", bad)}, root, members, other
        )[2]
        assert "`working-directory`" in problem and "is not a plain directory" in problem, bad
    # The job's and the workflow's default directory apply to a step that sets none.
    for where in ("job", "workflow"):
        doc = yaml.safe_load(_workflow("cargo build --release"))
        defaults = {"run": {"working-directory": "rust/ds-new"}}
        if where == "job":
            doc["jobs"]["j"]["defaults"] = defaults
        else:
            doc["defaults"] = defaults
        built, _, problems = kd_workflow.cargo_builds(
            {"w.yml": yaml.safe_dump(doc)}, root, members, other
        )
        assert problems == [] and set(built) == {"ds-new"}, (where, built, problems)


def test_a_shell_the_reader_does_not_know_is_refused_for_a_step_that_runs_cargo(tmp_path):
    """PowerShell is the default shell of a Windows runner and does not continue a line with a
    backslash: a script with one is read as bash only when it says ``shell: bash``."""
    root = _cargo_tree(tmp_path)
    script = "cargo build --release \\\n  -p ds-new"

    def ask(shell, text=script, defaults=None):
        step = {"run": text}
        if shell:
            step["shell"] = shell
        doc = {"on": "push", "jobs": {"j": {"steps": [step], "defaults": defaults}}}
        doc["jobs"]["j"] = {k: v for k, v in doc["jobs"]["j"].items() if v is not None}
        return kd_workflow.cargo_builds({"w.yml": yaml.safe_dump(doc)}, root, _MEMBERS, [])

    # The directory of this workflow is the repository root: name `rust` as the job default.
    inside = {"run": {"working-directory": "rust"}}
    built, _, problems = ask("bash", defaults=inside)
    assert set(built) == {"ds-new"} and problems == []
    assert (
        set(ask("sh -e {0}", defaults=inside)[0]) == {"ds-new"}
        and not ask("sh", defaults=inside)[2]
    )
    for shell in ("pwsh", "powershell", "cmd"):
        (problem,) = ask(shell, defaults=inside)[2]
        assert f"runs cargo under `shell: {shell}`" in problem, problem
    for shell in ("python", "ruby {0}"):  # not shell at all: refused as that too (`unread_steps`)
        problems = ask(shell, defaults=inside)[2]
        assert any(f"runs cargo under `shell: {shell}`" in p for p in problems), problems
        assert any(f"runs `shell: {shell.split()[0]}`" in p for p in problems), problems
    (continued,) = ask(None, defaults=inside)[2]
    assert "a line continued with a backslash and sets no `shell`" in continued, continued
    # A shell set for the job's steps counts, and one line with no continuation is read as it is.
    (jobwide,) = ask(None, defaults={"run": {"working-directory": "rust", "shell": "pwsh"}})[2]
    assert "runs cargo under `shell: pwsh`" in jobwide
    built, _, problems = ask(None, "cargo build --release -p ds-new", defaults=inside)
    assert set(built) == {"ds-new"} and problems == []
    # A script that never says cargo is not asked which shell it runs under.
    assert ask("pwsh", "echo hello", defaults=inside)[2] == []


def test_an_action_that_runs_cargo_and_an_unreadable_workflow_are_refused(tmp_path):
    root = _cargo_tree(tmp_path)
    text = yaml.safe_dump(
        {
            "on": "push",
            "jobs": {
                "j": {
                    "runs-on": "x",
                    "steps": [
                        {
                            "uses": "actions-rs/cargo@v1",
                            "with": {"command": "build", "args": "--release"},
                        }
                    ],
                }
            },
        }
    )
    got = kd_workflow.cargo_builds({"w.yml": text}, root, _MEMBERS, [])[2]
    assert (
        len(got) == 1 and "runs the action `actions-rs/cargo@v1`, which runs cargo" in got[0]
    ), got
    got = kd_workflow.cargo_builds({"a.yml": "a: [", "b.yml": "- 1\n"}, root, _MEMBERS, [])[2]
    assert any(p.startswith("a.yml is not valid YAML") for p in got), got
    assert any(p.startswith("b.yml is not a mapping") for p in got), got
    dup = "jobs:\n  j:\n    steps: []\n    steps: []\n"
    assert "not valid YAML" in kd_workflow.cargo_builds({"c.yml": dup}, root, _MEMBERS, [])[2][0]


@pytest.mark.parametrize("script, directory", _RELEASE_OF_NEW)
def test_the_gate_fails_for_a_new_binary_crate_built_in_any_spelling(
    tmp_path, policy, script, directory
):
    """Through ``shipped_problems`` as ``check`` calls it, with the policy's own list: ``ds-new`` is
    compiled for release by a workflow and is not in ``shipped``, so the gate fails by name; and
    it fails the other way when the workflow no longer builds ``ds-cli``."""
    root = _cargo_tree(tmp_path)
    if directory and directory.endswith("-NOT"):
        pytest.skip("a debug install compiles nothing for release")
    texts = {
        ".github/workflows/rust.yml": _workflow("cargo build --release -p ds-cli", "rust"),
        ".github/workflows/other.yml": _workflow(script, directory),
    }
    (problem,) = kd.shipped_problems(["ds-cli"], texts, root, _MEMBERS, {})
    assert problem.startswith(
        ".github/workflows/other.yml: job 'j' step 1 (build) compiles `ds-new`"
    )
    assert kd.shipped_problems(["ds-cli", "ds-new"], texts, root, _MEMBERS, {}) == []
    (gone,) = kd.shipped_problems(["ds-cli", "ds-new", "ds-store"], texts, root, _MEMBERS, {})
    assert "names 'ds-store', which no workflow" in gone


def test_another_workflow_file_is_read_and_so_is_every_job(tmp_path):
    root = _cargo_tree(tmp_path)
    nested = yaml.safe_dump(
        {
            "on": "push",
            "jobs": {
                "first": {"steps": [{"run": "cargo test"}]},
                "second": {
                    "steps": [{"run": "cargo build --release -p ds-new"}],
                    "defaults": {"run": {"working-directory": "rust"}},
                },
            },
        }
    )
    got = kd.shipped_problems(["ds-cli"], {"x.yml": nested}, root, _MEMBERS, {})
    assert any("x.yml: job 'second' step 1 (unnamed) compiles `ds-new`" in p for p in got), got
    assert kd.shipped_problems(["ds-new"], {"x.yml": nested}, root, _MEMBERS, {}) == []
    # Only the files with a workflow extension are read from the directory.
    wf = root / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "a.yml").write_text(nested, encoding="utf-8")
    (wf / "B.YAML").write_text(nested, encoding="utf-8")
    (wf / "notes.txt").write_text("cargo build --release -p ds-new", encoding="utf-8")
    assert sorted(kd._workflow_texts(root)) == [
        ".github/workflows/B.YAML",
        ".github/workflows/a.yml",
    ]


def test_the_other_workspaces_table_is_held_to_what_the_workflows_do(tmp_path):
    root = _cargo_tree(tmp_path)
    long = "x" * kd.MIN_REASON
    flow = {"w.yml": _workflow("cargo build --release", "other/ws")}
    clean = {"w.yml": _workflow("cargo build --release -p ds-cli", "rust")}

    def ask(texts, other, shipped=("ds-cli",)):
        return kd.shipped_problems(list(shipped), texts, root, _MEMBERS, other)

    assert ask(flow, {"other/ws": long}, shipped=()) == []
    # Unnamed: refused, with the directory.
    (unnamed,) = ask(flow, {}, shipped=())
    assert "`other/ws`" in unnamed and "`other_workspaces` of the policy does not name" in unnamed
    # Stale: no workflow builds in it, or it has no Cargo.toml.
    (stale,) = ask(clean, {"other/ws": long})
    assert stale == (
        f"other/ws: `other_workspaces` in {kd.POLICY_NAME} names it, but no workflow builds in it "
        f"any more; remove it"
    )
    got = ask(clean, {"nowhere": long})
    assert any("names it, but it has no Cargo.toml" in p for p in got), got
    # A reason that says nothing, and a table that is not one.
    for reason in ("", "glue", " " * 60 + "glue", None, 5):
        (weak,) = ask(flow, {"other/ws": reason}, shipped=())
        assert weak.startswith("other/ws: its `other_workspaces` reason is not text of"), reason
    (shape,) = ask(clean, ["other/ws"])
    assert shape == f"`other_workspaces` in {kd.POLICY_NAME} is not a table of directory to reason"


def test_check_reads_the_local_crates_of_the_closures(policy, scanner, tmp_path, monkeypatch):
    """``check`` calls the closure rule and the workflow rule for ``shipped``: a part dropped from
    it fails here."""
    repo = _mini_repo(tmp_path)
    _fake_cargo(monkeypatch, policy, repo)
    assert kd.check(repo, scanner=scanner) == []
    text = (repo / kd.POLICY).read_text(encoding="utf-8")
    start = text.index("  ds-doors:\n    ")
    end = text.index("  ds-install:\n", start)
    (repo / kd.POLICY).write_text(text[:start] + text[end:], encoding="utf-8")
    (problem,) = kd.check(repo, scanner=scanner)
    assert problem.startswith("ds-doors: is compiled into ds-cli and is neither scanned")
    (repo / kd.POLICY).write_text(
        text.replace("shipped: [ds-cli]", "shipped: []"), encoding="utf-8"
    )
    problems = kd.check(repo, scanner=scanner)
    assert any("compiles `ds-cli` with a release profile" in p for p in problems), problems


@needs_cargo
def test_a_function_appended_to_ds_authority_is_refused_and_really_compiled(
    policy, scanner, tmp_path
):
    """The repro of the verifier of DEF-71: ``ds-authority`` is linked by ``ds-checks`` and the
    policy did not scan it. A real cargo compiles the appended function into the kernel crate
    (its MIR is emitted), and the source scan, which now reads ``ds-authority``, refuses it."""
    rust = _copy_crate(tmp_path, "ds-authority")
    _put(rust, "ds-authority", {"src/lib.rs": "\n" + _PLANTED_EVIL}, append=True)
    got = _gate(policy, scanner, rust, "ds-authority")
    assert any("src/lib.rs uses net" in p for p in got), got
    assert any("src/lib.rs uses process" in p for p in got), got
    clean = _copy_crate(tmp_path / "clean", "ds-authority")
    assert _gate(policy, scanner, clean, "ds-authority") == []
    # Ground truth: the function is in the object cargo builds for the kernel crate that links it.
    work = tmp_path / "oracle"
    shutil.copytree(REPO / "rust", work / "rust", ignore=shutil.ignore_patterns("target", ".git"))
    _put(work / "rust", "ds-authority", {"src/lib.rs": "\n" + _PLANTED_EVIL}, append=True)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "RUSTFLAGS"))}
    env.update(CARGO_TARGET_DIR=str(work / "target"), CARGO_NET_OFFLINE="true")
    built = subprocess.run(
        [
            kd.find_cargo(),
            "rustc",
            "--manifest-path",
            str(work / "rust" / "ds-checks" / "Cargo.toml"),
        ]
        + ["-p", "ds-authority", "--lib", "--", "--emit=mir"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    assert built.returncode == 0, built.stderr[-600:]
    mir = [p for p in (work / "target").rglob("*.mir") if p.name.startswith("ds_authority")]
    assert mir and any("fn evil" in p.read_text(encoding="utf-8", errors="replace") for p in mir)


# --- the wording of the path rule, the [project] member and the root manifest link ----------------


def test_the_path_rule_is_worded_as_the_gate_enforces_it(tmp_path):
    """A member's path is ``../<crate>``; rust/Cargo.toml, which is in rust/, spells ``<crate>``."""
    member = {
        "rust/Cargo.toml": _ws(["ds-a", "ds-b"]),
        **_tree("rust/ds-a", _crate("ds-a", '[dependencies]\nds-b = { path = "ds-b" }\n')),
        **_tree("rust/ds-b", _crate("ds-b")),
    }
    root = {
        "rust/Cargo.toml": _ws(
            ["ds-a", "ds-b"], '[workspace.dependencies]\nds-b = { path = "../ds-b" }\n'
        ),
        **_tree("rust/ds-a", _crate("ds-a")),
        **_tree("rust/ds-b", _crate("ds-b")),
    }
    for name, files, wrong in (
        ("member", member, "ds-a"),
        ("root", root, "[workspace.dependencies]"),
    ):
        repo = tmp_path / name
        for rel, text in files.items():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text, encoding="utf-8")
        problems = kd.workspace_layout_problems(repo, repo / "rust", _PLAIN_POLICY)
        (said,) = [p for p in problems if wrong in p and "has the path" in p]
        assert ("`../<crate>`" in said) == (name == "member"), said
        assert ("`<crate>` with" in said) == (name == "root"), said
    text = (REPO / kd.POLICY).read_text(encoding="utf-8")
    assert "`../<crate>` in the manifest of a" in " ".join(text.split())
    assert "`<crate>` (no `../`) in rust/Cargo.toml" in " ".join(text.split())
    doc = " ".join(
        (REPO / "docs/architecture/kernel-language-split.md").read_text(encoding="utf-8").split()
    )
    assert "`../<crate>` (`<crate>` in `rust/Cargo.toml`)" in doc
    assert "`<crate>` in `rust/Cargo.toml`" in " ".join(
        (kd.__doc__ or "").replace("``", "`").split()
    )


def test_a_member_with_a_project_table_is_not_said_to_build_the_crate_none(tmp_path):
    repo = tmp_path / "repo"
    files = {
        "rust/Cargo.toml": _ws(["ds-a"]),
        "rust/ds-a/Cargo.toml": _pkg("ds-a").replace("[package]", "[project]"),
        "rust/ds-a/src/lib.rs": "",
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    (problem,) = kd.workspace_layout_problems(repo, repo / "rust", _PLAIN_POLICY)
    assert "None" not in problem, problem
    assert "rust/ds-a/Cargo.toml has no [package] table naming a crate" in problem
    assert "a [project] table is not one" in problem


def test_a_root_manifest_that_is_a_link_is_refused(tmp_path, monkeypatch):
    """The link check of ``rust/Cargo.toml``: cargo reads what the link points at and a checkout
    that makes no links writes text there. It is the only message of the tree below."""
    repo = tmp_path / "repo"
    for rel, text in {
        "rust/Cargo.toml": _ws(["ds-a"]),
        **_tree("rust/ds-a", _crate("ds-a")),
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    assert kd.workspace_layout_problems(repo, repo / "rust", _PLAIN_POLICY) == []
    manifest = repo / "rust" / "Cargo.toml"
    real = kd._is_link
    monkeypatch.setattr(kd, "_is_link", lambda path: path == manifest or real(path))
    assert kd.workspace_layout_problems(repo, repo / "rust", _PLAIN_POLICY) == [
        "rust/Cargo.toml is a symbolic link or a junction"
    ]
    monkeypatch.undo()
    # And with a real file link, where the account may make one.
    target = repo / "elsewhere.toml"
    manifest.replace(target)
    try:
        os.symlink(target, manifest)
    except (OSError, NotImplementedError):
        return
    assert "rust/Cargo.toml is a symbolic link or a junction" in kd.workspace_layout_problems(
        repo, repo / "rust", _PLAIN_POLICY
    )
