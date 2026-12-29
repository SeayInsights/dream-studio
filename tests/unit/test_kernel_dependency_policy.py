"""A dependency change to a kernel crate fails CI unless the policy declares it.

The cargo-backed tests recompute each kernel crate's closure from ``cargo tree --locked`` (about a
second once the sources are fetched, so they need cargo and, on a cold cache, the network). The
rest exercise the comparison and the workflow check on data, so they run anywhere.
"""

from __future__ import annotations

import copy
import shutil
from pathlib import Path

import pytest
import yaml

from core.gates import kernel_dependencies as kd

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
    return {
        crate: {
            "third_party": set(e["allow"]),
            "direct_third_party": set(e["direct"]),
            "direct_workspace": set(e["workspace"]),
        }
        for crate, e in policy["crates"].items()
    }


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
    observed["ds-store"]["third_party"].add("left-pad")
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
    observed["ds-checks"]["direct_third_party"].add("serde")
    observed["ds-checks"]["third_party"].add("serde")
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
    got = kd.parse_tree(out, {"ds-store", "ds-events"})
    assert got["direct_workspace"] == {"ds-events"}
    assert got["direct_third_party"] == {"rusqlite", "thiserror-impl"}
    assert got["third_party"] == {"uuid", "rusqlite", "libsqlite3-sys", "cc", "thiserror-impl"}


# --- the kernel modules of ds-native ----------------------------------------------------------


def test_the_kernel_modules_of_ds_native_use_only_the_crates_they_declare(policy):
    entry = policy["crates"]["ds-native"]
    deps = set(entry["direct"])
    assert kd.module_violations(REPO / "rust", "ds-native", entry, deps) == []


def test_a_kernel_module_that_starts_using_another_crate_fails(policy, tmp_path):
    rust = tmp_path / "rust"
    src = rust / "ds-native" / "src"
    src.mkdir(parents=True)
    real = REPO / "rust" / "ds-native" / "src"
    shutil.copytree(real / "contain", src / "contain")
    shutil.copy2(real / "contain.rs", src / "contain.rs")
    text = (real / "egress.rs").read_text(encoding="utf-8")
    (src / "egress.rs").write_text(
        text + "\nfn leak() { sha2::Sha256::new(); }\n", encoding="utf-8"
    )
    entry = policy["crates"]["ds-native"]
    got = kd.module_violations(rust, "ds-native", entry, set(entry["direct"]))
    assert got == [("ds-native/src/egress.rs", "sha2")]


def test_a_mention_in_a_comment_is_not_a_use(policy, tmp_path):
    rust = tmp_path / "rust"
    src = rust / "ds-native" / "src"
    src.mkdir(parents=True)
    (src / "egress.rs").write_text(
        "// sha2::Sha256 is not used here\nfn f() {}\n", encoding="utf-8"
    )
    entry = copy.deepcopy(policy["crates"]["ds-native"])
    entry["kernel_modules"]["paths"] = ["src/egress.rs"]
    assert kd.module_violations(rust, "ds-native", entry, set(entry["direct"])) == []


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
    with pytest.raises(kd.PolicyError, match="lock"):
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
    changed = [str(kd.POLICY).replace("\\", "/"), "core/gates/kernel_dependencies.py"]
    assert triggers(changed, patterns) == changed
