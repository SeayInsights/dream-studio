from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from core.shared_intelligence.contract_registry import (
    change_impact_report,
    contract_registry,
    validate_contract_registry,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_contract_registry_has_required_release_blocking_domains() -> None:
    registry = contract_registry()

    assert validate_contract_registry(registry) == []
    assert registry["derived_view"] is True
    assert registry["primary_authority"] is False
    assert registry["db_write_authorized"] is False
    domain_ids = {domain["domain_id"] for domain in registry["domains"]}
    assert domain_ids >= {
        "contract_atlas",
        "shared_intelligence_adapters",
        "sqlite_schema_authority",
        "dashboard_runtime",
        "workflow_and_hooks",
        "release_publication_gate",
    }
    assert all(domain["release_blocking"] is True for domain in registry["domains"])


def test_harness_gate_policy_changes_require_runtime_and_structure_docs() -> None:
    report = change_impact_report(["canonical/policies/pre-push.yaml"])
    assert report["status"] == "fail"
    assert {domain["domain_id"] for domain in report["blocking_domains"]} >= {
        "workflow_and_hooks",
        "repo_structure_navigation",
    }


def test_contract_docs_drift_blocks_source_change_without_required_docs() -> None:
    report = change_impact_report(["core/shared_intelligence/contract_atlas.py"])

    assert report["status"] == "fail"
    assert report["blocking_domain_count"] == 1
    blocking = report["blocking_domains"][0]
    assert blocking["domain_id"] == "contract_atlas"
    assert "docs/architecture/contract-atlas.md" in blocking["missing_required_doc_refs"]
    # docs/README.md assertion removed (Wave 7): README ungated from contract_atlas (O1 precedent).
    assert blocking["docs_update_required"] is True
    assert blocking["contract_atlas_update_required"] is True


def test_contract_docs_drift_passes_when_required_docs_are_refreshed() -> None:
    report = change_impact_report(
        [
            "core/shared_intelligence/contract_atlas.py",
            "docs/architecture/contract-atlas.md",
            "docs/README.md",
            "docs/operations/lint-format-baseline-policy.md",
        ]
    )

    assert report["status"] == "pass"
    impacted = [domain for domain in report["domains"] if domain["impacted"]]
    assert [domain["domain_id"] for domain in impacted] == ["contract_atlas"]
    assert impacted[0]["freshness_status"] == "fresh"
    assert impacted[0]["docs_update_required"] is False


def test_contract_docs_drift_supports_explicit_reviewed_no_change_decision() -> None:
    report = change_impact_report(
        ["core/config/database.py"],
        reviewed_no_change_domains=["sqlite_schema_authority"],
    )

    assert report["status"] == "pass"
    impacted = [domain for domain in report["domains"] if domain["impacted"]]
    assert impacted[0]["domain_id"] == "sqlite_schema_authority"
    assert impacted[0]["freshness_status"] == "docs_reviewed_no_change_needed"
    assert impacted[0]["docs_reviewed_no_change_needed"] is True


def test_contract_docs_drift_detects_private_artifact_publication_risk() -> None:
    report = change_impact_report([".dream-studio/state/studio.db"])

    assert report["status"] == "fail"
    assert report["publication_risk"]["private_artifact_risk_detected"] is True
    assert (
        "remove_private_artifact_from_repo_change_set"
        in report["publication_risk"]["required_actions"]
    )


def test_contract_docs_drift_cli_uses_explicit_changed_files() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "interfaces/cli/contract_docs_drift_gate.py",
            "--changed-file",
            "interfaces/cli/ci_gate.py",
            "--changed-file",
            "interfaces/cli/contract_docs_drift_gate.py",
            "--changed-file",
            "docs/operations/lint-format-baseline-policy.md",
            "--changed-file",
            "docs/PUBLICATION_BOUNDARY.md",
            "--changed-file",
            "docs/operations/repo-publication-privacy.md",
            "--changed-file",
            "docs/operations/external-project-validation-pipeline.md",
            "--changed-file",
            "docs/operations/docker-module-profiles.md",
            "--changed-file",
            "docs/reference/gates.md",
            "--changed-file",
            "docs/operations/lightweight-github-ci-strategy.md",
            "--changed-file",
            "README.md",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "pass"
    assert payload["impacted_domain_count"] == 1
    assert any(domain["domain_id"] == "release_publication_gate" for domain in payload["domains"])


def test_contract_docs_drift_cli_fails_on_missing_impacted_docs() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "interfaces/cli/contract_docs_drift_gate.py",
            "--changed-file",
            "core/config/database.py",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )

    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["status"] == "fail"
    assert payload["blocking_domains"][0]["domain_id"] == "sqlite_schema_authority"
    assert "docs/DATABASE.md" in payload["blocking_domains"][0]["missing_required_doc_refs"]


def test_changed_files_covers_full_branch_not_just_last_commit(tmp_path, monkeypatch) -> None:
    """WO-GATE-PARITY regression: the base-ref diff must capture the FULL branch
    change set (merge-base three-dot diff), including a contract-domain file
    changed in an earlier commit than the one being pushed."""
    import argparse

    import interfaces.cli.contract_docs_drift_gate as gate_mod

    repo = tmp_path / "repo"
    repo.mkdir()
    run = dict(cwd=str(repo), capture_output=True, text=True, check=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], **run)
    subprocess.run(["git", "config", "user.email", "t@t"], **run)
    subprocess.run(["git", "config", "user.name", "t"], **run)
    (repo / "base.txt").write_text("base", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], **run)
    subprocess.run(["git", "commit", "-q", "-m", "base"], **run)
    subprocess.run(["git", "checkout", "-q", "-b", "feature"], **run)
    # Commit 1: the contract-domain source change.
    (repo / "sqlite_bootstrap.py").write_text("v1", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], **run)
    subprocess.run(["git", "commit", "-q", "-m", "touch contract domain"], **run)
    # Commit 2 (the one "being pushed"): an unrelated change.
    (repo / "other.txt").write_text("v1", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], **run)
    subprocess.run(["git", "commit", "-q", "-m", "unrelated"], **run)

    monkeypatch.setattr(gate_mod, "REPO_ROOT", repo)
    monkeypatch.delenv("DREAM_STUDIO_CHANGED_FILES", raising=False)
    monkeypatch.delenv("DREAM_STUDIO_BASE_REF", raising=False)
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    args = argparse.Namespace(
        changed_file=[], changed_files=None, base_ref="main", docs_reviewed_no_change=[]
    )

    files = gate_mod._changed_files(args)

    assert "sqlite_bootstrap.py" in files, "earlier-commit change missing from change set"
    assert "other.txt" in files


def test_docs_drift_runs_in_both_pre_push_and_ci_and_blocks_in_both() -> None:
    """docs-drift runs in pre-push AND CI, and blocks in both.

    WO-GATE-PARITY (#269) originally made it blocking in both lanes, because an
    advisory local tier let PR #263 push green and then fail all three matrix
    platforms on the same drift. #752 (db4c23f) later gave it CI as its one
    home, reasoning the two blocking copies were redundant since CI always
    catches it -- accepting, as the cost of that trade, that drift would then
    surface from a 3-platform CI round trip instead of your own push.

    That cost was too high: a push passed every local gate and went red on all
    three CI platforms on this exact drift the same week -- the #263 failure
    mode recurring for the same reason (a local gate that cannot see what CI
    will see), just with the redundant copy removed instead of demoted. Both
    copies are restored, asserted here rather than left to be rediscovered a
    third time: the two lanes must invoke the identical script (so the trailer
    escape in interfaces/cli/_gate_review_context.py behaves identically in
    both) and both must block, not warn.
    """
    import yaml

    manifest = yaml.safe_load(
        (REPO_ROOT / "canonical" / "policies" / "pre-push.yaml").read_text(encoding="utf-8")
    )
    local = [g for g in manifest["gates"] if g["id"] == "docs-drift"]
    assert local, "docs-drift is missing from pre-push -- a push can go green locally and red on CI"
    (local_gate,) = local
    assert local_gate["tier"] == "blocking", "an advisory local docs-drift is PR #263 again"
    assert local_gate["command"] == [
        "py",
        "interfaces/cli/contract_docs_drift_gate.py",
    ], "pre-push must invoke the identical script CI does"
    assert (
        local_gate.get("env", {}).get("DREAM_STUDIO_BASE_REF") == "origin/main"
    ), "pre-push must diff the same branch point CI resolves (origin/<base>, default main)"

    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "contract_docs_drift_gate" in ci, "docs-drift lost its CI home"
    assert (
        "continue-on-error" not in ci.split("Contract docs drift")[1][:200]
    ), "the CI copy must block, or #263 can happen again"


def test_ci_workflow_pins_changed_files_env_for_both_ambient_readers() -> None:
    """contract_docs_drift_gate.py AND contract_atlas_lifecycle_gate.py both honor
    DREAM_STUDIO_CHANGED_FILES as an override that bypasses git-based diffing
    entirely. pre-push.yaml's manifest and ci_gate.py's isolated check env are
    already pinned against an ambient value replacing real detection; ci.yml's
    own "Contract docs drift" and "Contract Atlas lifecycle" steps were not,
    even though both run the same two scripts -- a value carried over from an
    earlier step in the same job (or a self-hosted runner's leftover
    environment) would silently replace real detection there too."""
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    for step_name, script in (
        ("Contract docs drift", "contract_docs_drift_gate"),
        ("Contract Atlas lifecycle", "contract_atlas_lifecycle_gate"),
    ):
        assert script in ci, f"{step_name} lost its CI home"
        step_block = ci.split(step_name)[1].split("- name:")[0]
        assert 'DREAM_STUDIO_CHANGED_FILES: ""' in step_block, (
            f"the {step_name!r} CI step does not pin DREAM_STUDIO_CHANGED_FILES -- an "
            "ambient value could silently replace real git-based detection"
        )


def test_gates_docs_do_not_claim_atlas_leak_blocks_pre_push() -> None:
    """docs/reference/gates.md and docs/operations/gates.md must not claim
    atlas-leak is a pre-push gate. It runs CI-only
    (interfaces/cli/contract_atlas_lifecycle_gate.py is not registered in
    canonical/workflows/pre-push.yaml) -- both docs previously listed it in
    the exact same Pre-Push Gate table as docs-drift with no qualifier,
    stale since #752 removed it from pre-push (the same commit that removed
    docs-drift) and nothing ever corrected the claim."""
    import yaml

    manifest = yaml.safe_load(
        (REPO_ROOT / "canonical" / "policies" / "pre-push.yaml").read_text(encoding="utf-8")
    )
    assert not [g for g in manifest["gates"] if g["id"] == "atlas-leak"], (
        "atlas-leak is back in pre-push.yaml -- the CI-only doc claims this test guards need "
        "a matching update"
    )
    for doc_path in ("docs/reference/gates.md", "docs/operations/gates.md"):
        text = (REPO_ROOT / doc_path).read_text(encoding="utf-8")
        assert "atlas-leak" in text, f"{doc_path} lost its atlas-leak mention entirely"
        assert "CI-only" in text, (
            f"{doc_path} mentions atlas-leak without saying it is CI-only -- a reader could "
            "read it as a pre-push gate again"
        )


def test_pre_push_docs_drift_gate_blocks_a_real_missing_doc_case() -> None:
    """Runs the pre-push manifest's actual docs-drift entry through
    core.gates.pre_push.run_gate -- the same subprocess-plus-env-merge path
    `git push` takes -- against a real missing-doc case: a change to
    core/shared_intelligence/contract_atlas.py, which the contract_atlas domain
    requires docs/architecture/contract-atlas.md beside (see
    test_contract_docs_drift_blocks_source_change_without_required_docs above),
    with no doc refresh and no Docs-Reviewed-No-Change trailer supplied.

    Proves the wired gate actually blocks a real case when pre-push runs it,
    not only that the manifest happens to name the right id and tier.
    """
    from core.gates import pre_push as pre_push_mod

    manifest = pre_push_mod.load_manifest()
    gate = next(g for g in manifest["gates"] if g["id"] == "docs-drift")
    assert gate["tier"] == "blocking"

    # `py` (the manifest's literal interpreter) is a Windows-only launcher and
    # does not exist on the ubuntu/macos review containers -- swap in
    # sys.executable, same convention tests/unit/gates/test_pre_push.py uses
    # for every synthetic gate it runs, and keep the rest of the real command.
    # --changed-file is the explicit, documented flag for "what changed" (see
    # --help) -- preferred here over the DREAM_STUDIO_CHANGED_FILES env var,
    # which the manifest's own env now pins empty (see the ambient-env test
    # below) and which an explicit CLI arg makes unambiguous either way.
    # --base-ref HEAD gives this synthetic case an empty trailer range. A real
    # branch may carry a reviewed-no-change trailer for the same domain; letting
    # it into this test would test that unrelated commit instead of the gate.
    gate = dict(gate)
    gate["command"] = [
        sys.executable,
        *gate["command"][1:],
        "--changed-file",
        "core/shared_intelligence/contract_atlas.py",
        "--base-ref",
        "HEAD",
    ]

    result = pre_push_mod.run_gate(gate, repo_root=REPO_ROOT)

    assert result.passed is False, (
        "docs-drift did not block a real contract_atlas change with no doc refresh and no "
        f"reviewed-no-change trailer:\n{result.stdout_tail}\n{result.stderr_tail}"
    )
    assert result.exit_code != 0


def test_pre_push_docs_drift_gate_degrades_gracefully_with_no_resolvable_base_ref() -> None:
    """Pre-push runs on a machine where `origin/main` may not resolve -- no
    `origin` remote, a clone that has not fetched, a first push with no
    upstream. contract_docs_drift_gate.py::_changed_files degrades for an
    unresolvable base ref by enumerating every file git tracks at HEAD
    (`_git_ls_files`) rather than raising -- but that fallback was never
    exercised through the actual pre-push invocation this gate now gets. Pins
    it there so a future change on either side cannot reintroduce a crash or a
    hang that would refuse every push on such a machine. Detached HEAD and a
    branch with no upstream need no equivalent case: the gate diffs the fixed
    ref name `origin/main`, never `HEAD`'s own branch or its upstream, so
    those two states cannot affect it either way."""
    from core.gates import pre_push as pre_push_mod

    manifest = pre_push_mod.load_manifest()
    gate = next(g for g in manifest["gates"] if g["id"] == "docs-drift")
    gate = dict(gate)
    gate["command"] = [sys.executable, *gate["command"][1:]]
    gate["env"] = {
        **(gate.get("env") or {}),
        "DREAM_STUDIO_BASE_REF": "origin/this-ref-does-not-exist-anywhere",
    }

    result = pre_push_mod.run_gate(gate, repo_root=REPO_ROOT, timeout_seconds=30)

    assert result.exit_code != -1, (
        "an unresolvable base ref crashed or hung the gate instead of degrading gracefully:\n"
        f"{result.stdout_tail}\n{result.stderr_tail}"
    )
    # exit_code != -1 alone would not catch an UNCAUGHT exception inside the gate
    # script itself: Python's own crash exit (1) is indistinguishable from a real
    # "docs are stale" failure (also exit 1) by exit code alone. Only the traceback
    # in stderr tells them apart, so check for it directly.
    assert "Traceback" not in result.stderr_tail, (
        "an unresolvable base ref crashed the gate script (uncaught exception) rather than "
        f"degrading to its documented git-ls-files fallback:\n{result.stderr_tail}"
    )


def test_pre_push_docs_drift_manifest_neutralizes_ambient_changed_files_env(monkeypatch) -> None:
    """A developer's shell could have DREAM_STUDIO_CHANGED_FILES exported for
    an unrelated reason -- it is a real, intentional escape hatch the gate
    script honors (see --help) that completely bypasses git-based detection.
    CI only ever ran this script in a clean Actions runner where a stray
    export could not exist; pre-push runs it inside exactly that developer
    shell. core.gates.pre_push.run_gate merges the AMBIENT process
    environment UNDER the gate's own manifest env
    (`{**os.environ, **gate_env}`), so the manifest must pin
    DREAM_STUDIO_CHANGED_FILES to override any ambient value, or a value left
    exported for something else silently replaces this gate's detection on
    every push made from that shell."""
    from core.gates import pre_push as pre_push_mod

    manifest = pre_push_mod.load_manifest()
    gate = next(g for g in manifest["gates"] if g["id"] == "docs-drift")
    gate = dict(gate)
    gate["command"] = [sys.executable, *gate["command"][1:]]

    # Poison the AMBIENT environment -- what run_gate merges FIRST, before the
    # manifest's own env -- with a real domain-triggering path that has no
    # actual change behind it on this branch, so a leak would flip a correct
    # pass into a false, confusing fail.
    monkeypatch.setenv("DREAM_STUDIO_CHANGED_FILES", "core/shared_intelligence/contract_atlas.py")

    result = pre_push_mod.run_gate(gate, repo_root=REPO_ROOT)

    assert result.passed is True, (
        "an ambient DREAM_STUDIO_CHANGED_FILES leaked through the manifest's own env and "
        f"replaced real git-based detection:\n{result.stdout_tail}\n{result.stderr_tail}"
    )


def _init_bare_repo(tmp_path: Path) -> Path:
    """A tmp repo with one base commit and NO `origin` remote of any kind --
    the "fresh checkout, nothing configured" scenario the base-ref fallback
    must handle without going blind."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    run = dict(cwd=str(repo), capture_output=True, text=True, check=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], **run)
    subprocess.run(["git", "config", "user.email", "t@t"], **run)
    subprocess.run(["git", "config", "user.name", "t"], **run)
    (repo / "base.txt").write_text("base", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], **run)
    subprocess.run(["git", "commit", "-q", "-m", "base"], **run)
    return repo


def test_no_resolvable_base_ref_still_sees_a_committed_private_artifact(
    tmp_path, monkeypatch
) -> None:
    """WO-DOCS-DRIFT-BLIND-FALLBACK reproduction: a fresh checkout with no
    `origin` remote at all, a file matching PRIVATE_ARTIFACT_PATTERNS already
    committed to HEAD, and a clean working tree. Before the fix, base_ref
    ("origin/main") failed to resolve, that failure was indistinguishable
    from "zero changes", and the fallback (--cached + worktree-vs-HEAD +
    untracked) only ever looks at UNCOMMITTED state -- so a file already
    committed to HEAD was invisible, changed_files came back [], and
    private_artifact_risk_detected stayed False with status: pass."""
    import argparse

    import interfaces.cli.contract_docs_drift_gate as gate_mod

    repo = _init_bare_repo(tmp_path)
    run = dict(cwd=str(repo), capture_output=True, text=True, check=True)
    # Root-level, deliberately: the plainest shape of a private artifact, and the
    # one PRIVATE_ARTIFACT_PATTERNS' fnmatch-based matching used to miss entirely
    # (fnmatch has no real globstar -- a leading "**/" still requires a literal
    # "/" somewhere in the path, so "**/*.db" never matched a root-level file).
    (repo / "studio.db").write_bytes(b"not a real sqlite file, just needs to match")
    subprocess.run(["git", "add", "-A"], **run)
    subprocess.run(["git", "commit", "-q", "-m", "feat: add a database file"], **run)
    remotes = subprocess.run(["git", "remote"], **run).stdout
    assert remotes.strip() == "", "test setup must have no origin remote to reproduce this"

    monkeypatch.setattr(gate_mod, "REPO_ROOT", repo)
    monkeypatch.delenv("DREAM_STUDIO_CHANGED_FILES", raising=False)
    monkeypatch.delenv("DREAM_STUDIO_BASE_REF", raising=False)
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    args = argparse.Namespace(
        changed_file=[], changed_files=None, base_ref="origin/main", docs_reviewed_no_change=[]
    )

    changed = gate_mod._changed_files(args)

    assert (
        "studio.db" in changed
    ), f"a committed private artifact went undetected with no origin remote: {changed}"
    report = change_impact_report(changed)
    assert report["publication_risk"]["private_artifact_risk_detected"] is True
    assert report["status"] == "fail"


def test_a_genuinely_empty_diff_is_not_replaced_by_an_unrelated_working_tree_file(
    tmp_path, monkeypatch
) -> None:
    """A resolvable base_ref reporting a genuinely empty diff (HEAD IS
    origin/main, nothing committed beyond it) must not be treated the same as
    an UNRESOLVABLE one. Before the fix, `if diff:` could not tell a real
    empty result apart from a failed git command -- both are falsy -- so both
    fell through to the staged/HEAD/untracked fallback, which then reported
    an unrelated file sitting in the working tree as if it were part of this
    push's diff."""
    import argparse

    import interfaces.cli.contract_docs_drift_gate as gate_mod

    repo = _init_bare_repo(tmp_path)
    run = dict(cwd=str(repo), capture_output=True, text=True, check=True)
    base_sha = subprocess.run(["git", "rev-parse", "HEAD"], **run).stdout.strip()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", base_sha], **run)
    # No new commit -- HEAD IS origin/main, so the diff against it is
    # genuinely, correctly empty. An unrelated file sits in the working tree,
    # uncommitted and untracked (someone's in-progress, unrelated edit).
    (repo / "unrelated_wip.txt").write_text("someone's in-progress edit", encoding="utf-8")

    monkeypatch.setattr(gate_mod, "REPO_ROOT", repo)
    monkeypatch.delenv("DREAM_STUDIO_CHANGED_FILES", raising=False)
    monkeypatch.delenv("DREAM_STUDIO_BASE_REF", raising=False)
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    args = argparse.Namespace(
        changed_file=[], changed_files=None, base_ref="origin/main", docs_reviewed_no_change=[]
    )

    changed = gate_mod._changed_files(args)

    assert changed == [], (
        "a genuinely empty diff against a resolvable base_ref picked up an unrelated "
        f"working-tree file instead of reporting no changes: {changed}"
    )


def test_engine_skill_coupling_domains_exist() -> None:
    """WO-SKILL-COUPLING: the three new deterministic engine→skill coupling domains
    must be registered and release-blocking."""
    registry = contract_registry()
    domain_ids = {domain["domain_id"] for domain in registry["domains"]}
    assert "work_orders_engine_skill_surface" in domain_ids
    assert "projects_engine_skill_surface" in domain_ids
    assert "milestones_engine_skill_surface" in domain_ids
    for domain in registry["domains"]:
        if domain["domain_id"] in (
            "work_orders_engine_skill_surface",
            "projects_engine_skill_surface",
            "milestones_engine_skill_surface",
        ):
            assert (
                domain["release_blocking"] is True
            ), f"{domain['domain_id']} must be release_blocking"


def test_work_orders_engine_change_triggers_skill_surface_domain() -> None:
    """A work_orders engine change must require the agent-facing statement of how work
    orders behave. That was canonical/skills/ds-workorder/SKILL.md until the pack was
    dissolved -- ten of its twenty rules were already registry entries under other names --
    and it is canonical/rules.yml now. The coupling is what this checks, not the path."""
    report = change_impact_report(["core/work_orders/verify.py"])

    wo_domain = next(
        (d for d in report["domains"] if d["domain_id"] == "work_orders_engine_skill_surface"),
        None,
    )
    assert wo_domain is not None
    assert wo_domain["impacted"] is True
    assert "canonical/rules.yml" in wo_domain["missing_required_doc_refs"]
    assert wo_domain["release_blocking"] is True


def test_work_orders_engine_change_passes_when_skill_doc_included() -> None:
    """Including canonical/skills/ds-workorder/SKILL.md in the changeset satisfies the coupling."""
    report = change_impact_report(["core/work_orders/verify.py", "canonical/rules.yml"])

    wo_domain = next(
        d for d in report["domains"] if d["domain_id"] == "work_orders_engine_skill_surface"
    )
    assert wo_domain["freshness_status"] == "fresh"
    assert wo_domain["missing_required_doc_refs"] == []


def test_contract_docs_drift_cli_accepts_reviewed_no_change() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "interfaces/cli/contract_docs_drift_gate.py",
            "--changed-file",
            "core/config/database.py",
            "--docs-reviewed-no-change",
            "sqlite_schema_authority",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "pass"
    sqlite_domain = next(
        domain for domain in payload["domains"] if domain["domain_id"] == "sqlite_schema_authority"
    )
    assert sqlite_domain["freshness_status"] == "docs_reviewed_no_change_needed"


def test_reviewed_no_change_env_var_reaches_blocking_lane() -> None:
    """WO-DOCS-DRIFT-REVIEWED-ESCAPE: the blocking lane invokes the gate with no
    flag, so DREAM_STUDIO_DOCS_REVIEWED_NO_CHANGE must be honored for an
    impacted domain (local-convenience signal)."""
    env = dict(os.environ)
    env["DREAM_STUDIO_DOCS_REVIEWED_NO_CHANGE"] = "sqlite_schema_authority"
    result = subprocess.run(
        [
            sys.executable,
            "interfaces/cli/contract_docs_drift_gate.py",
            "--changed-file",
            "core/config/database.py",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "pass"
    assert "sqlite_schema_authority" in payload["reviewed_no_change_domains"]
    sqlite_domain = next(
        d for d in payload["domains"] if d["domain_id"] == "sqlite_schema_authority"
    )
    assert sqlite_domain["freshness_status"] == "docs_reviewed_no_change_needed"


def _init_repo_with_trailer(tmp_path: Path, trailer_domain: str) -> Path:
    """Build a tmp repo: main baseline + a feature commit touching a real
    contract-domain source file, carrying a Docs-Reviewed-No-Change trailer."""
    repo = tmp_path / "repo"
    (repo / "core" / "config").mkdir(parents=True)
    run = dict(cwd=str(repo), capture_output=True, text=True, check=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], **run)
    subprocess.run(["git", "config", "user.email", "t@t"], **run)
    subprocess.run(["git", "config", "user.name", "t"], **run)
    (repo / "base.txt").write_text("base", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], **run)
    subprocess.run(["git", "commit", "-q", "-m", "base"], **run)
    subprocess.run(["git", "checkout", "-q", "-b", "feature"], **run)
    # A real sqlite_schema_authority source pattern so the domain is impacted.
    (repo / "core" / "config" / "database.py").write_text("v1", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], **run)
    subprocess.run(
        [
            "git",
            "commit",
            "-q",
            "-m",
            f"refactor: no behavior change\n\nDocs-Reviewed-No-Change: {trailer_domain}\n",
        ],
        **run,
    )
    return repo


def test_commit_trailer_reviewed_no_change_reaches_blocking_lane(tmp_path, monkeypatch) -> None:
    """WO-DOCS-DRIFT-REVIEWED-ESCAPE: a `Docs-Reviewed-No-Change: <domain>` commit
    trailer in the diff range must satisfy that impacted domain — this is the
    signal that travels identically through push and CI (both flag-less)."""
    import argparse

    import interfaces.cli.contract_docs_drift_gate as gate_mod
    from interfaces.cli import _gate_review_context as review_ctx

    repo = _init_repo_with_trailer(tmp_path, "sqlite_schema_authority")
    monkeypatch.setattr(gate_mod, "REPO_ROOT", repo)
    monkeypatch.delenv("DREAM_STUDIO_CHANGED_FILES", raising=False)
    monkeypatch.delenv("DREAM_STUDIO_BASE_REF", raising=False)
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    monkeypatch.delenv("DREAM_STUDIO_DOCS_REVIEWED_NO_CHANGE", raising=False)
    args = argparse.Namespace(
        changed_file=[], changed_files=None, base_ref="main", docs_reviewed_no_change=[]
    )

    reviewed = review_ctx.reviewed_no_change_domains(
        cli_domains=[], repo_root=repo, base_ref="main"
    )
    assert "sqlite_schema_authority" in reviewed

    report = change_impact_report(
        gate_mod._changed_files(args), reviewed_no_change_domains=reviewed
    )
    assert report["status"] == "pass"
    sqlite_domain = next(
        d for d in report["domains"] if d["domain_id"] == "sqlite_schema_authority"
    )
    assert sqlite_domain["impacted"] is True
    assert sqlite_domain["freshness_status"] == "docs_reviewed_no_change_needed"


def test_trailer_for_other_domain_does_not_false_pass_impacted_domain(
    tmp_path, monkeypatch
) -> None:
    """A trailer naming a different (or unknown) domain must NOT rescue the
    actually-impacted-but-undeclared domain — the escape is per-domain, not a
    blanket skip."""
    import argparse

    import interfaces.cli.contract_docs_drift_gate as gate_mod
    from interfaces.cli import _gate_review_context as review_ctx

    repo = _init_repo_with_trailer(tmp_path, "some_unrelated_domain")
    monkeypatch.setattr(gate_mod, "REPO_ROOT", repo)
    monkeypatch.delenv("DREAM_STUDIO_CHANGED_FILES", raising=False)
    monkeypatch.delenv("DREAM_STUDIO_BASE_REF", raising=False)
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    monkeypatch.delenv("DREAM_STUDIO_DOCS_REVIEWED_NO_CHANGE", raising=False)
    args = argparse.Namespace(
        changed_file=[], changed_files=None, base_ref="main", docs_reviewed_no_change=[]
    )

    reviewed = review_ctx.reviewed_no_change_domains(
        cli_domains=[], repo_root=repo, base_ref="main"
    )
    assert reviewed == ["some_unrelated_domain"]

    report = change_impact_report(
        gate_mod._changed_files(args), reviewed_no_change_domains=reviewed
    )
    assert report["status"] == "fail"
    assert report["blocking_domains"][0]["domain_id"] == "sqlite_schema_authority"
