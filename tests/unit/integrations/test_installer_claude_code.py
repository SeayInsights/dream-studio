from __future__ import annotations

from pathlib import Path

import pytest

from integrations.installer.base import RefusalError
from integrations.installer.claude_code import ClaudeCodeInstaller


@pytest.fixture
def canonical_root(tmp_path):
    root = tmp_path / "canonical"
    skill_dir = root / "skills" / "ds-bootstrap"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# ds-bootstrap advisory skill.", encoding="utf-8")
    return root


@pytest.fixture
def config_root(tmp_path):
    cr = tmp_path / "claude_config"
    cr.mkdir()
    return cr


def test_standalone_studio_install_plans_no_catalog_content(config_root, ds_home, monkeypatch):
    monkeypatch.setattr("core.config.catalog.content_root", lambda _root: None)
    plan = ClaudeCodeInstaller(config_root, "user", ds_home=ds_home).plan()
    assert not any("skills" in op.target.parts or "agents" in op.target.parts for op in plan.ops)


def test_attached_catalog_does_not_auto_install_or_advertise_roles(
    config_root, ds_home, tmp_path, monkeypatch
):
    catalog = tmp_path / "catalog"
    skill = catalog / "canonical" / "skills" / "project-management"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Project management\n", encoding="utf-8")
    agents = catalog / "canonical" / "agents"
    agents.mkdir()
    (agents / "project-manager.md").write_text("# Project manager\n", encoding="utf-8")
    (catalog / "packs.yaml").write_text(
        "schema_version: 2\npacks:\n  project-management:\n"
        "    skill: project-management\n    modes: [plan]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(catalog))
    installer = ClaudeCodeInstaller(config_root, "user", ds_home=ds_home, hook_mode="module")
    plan = installer.plan()
    assert not any("skills" in op.target.parts or "agents" in op.target.parts for op in plan.ops)
    projection = next(op.source_content for op in plan.ops if op.target.name == "AGENTS.md")
    assert "ds-project-management" not in projection
    assert "## Gate Definitions" in projection
    installer.install("execute")
    assert not (config_root / "skills").exists()
    assert not (config_root / "agents").exists()


def test_plan_does_not_copy_catalog_skill(config_root, canonical_root, ds_home):
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    plan = installer.plan()
    ops = {op.target.name: op for op in plan.ops}
    assert "SKILL.md" not in ops


def test_plan_includes_settings_json_merge(config_root, canonical_root, ds_home):
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    plan = installer.plan()
    ops = {op.target.name: op for op in plan.ops}
    assert "settings.json" in ops
    assert ops["settings.json"].op == "merge_json"


def test_plan_always_skips_settings_local_json(config_root, canonical_root, ds_home):
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    plan = installer.plan()
    ops = {op.target.name: op for op in plan.ops}
    assert "settings.local.json" in ops
    assert ops["settings.local.json"].op == "skip"
    assert "private/local" in ops["settings.local.json"].reason


def test_settings_local_json_never_written_even_in_execute(config_root, canonical_root, ds_home):
    (config_root / "settings.local.json").write_text('{"private": true}', encoding="utf-8")
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    result = installer.install("execute")
    written = [r["path"] for r in result["files_written"]]
    assert not any("settings.local.json" in p for p in written)


def test_install_refusal_on_bad_mode(config_root, canonical_root, ds_home):
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    with pytest.raises(RefusalError):
        installer.install("approve")


def test_dry_run_writes_nothing(config_root, canonical_root, ds_home):
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    result = installer.install("dry_run")
    assert result["mode"] == "dry_run"
    assert result["files_written"] == []
    skill_target = config_root / "skills" / "ds-bootstrap" / "SKILL.md"
    assert not skill_target.exists()


def test_execute_does_not_copy_catalog_skill(config_root, canonical_root, ds_home):
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    result = installer.install("execute")
    assert result["mode"] == "execute"
    skill_md = config_root / "skills" / "ds-bootstrap" / "SKILL.md"
    assert not skill_md.exists()


def test_execute_writes_settings_json(config_root, canonical_root, ds_home):
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    installer.install("execute")
    settings = config_root / "settings.json"
    assert settings.exists()


def test_execute_preserves_existing_settings_keys(config_root, canonical_root, ds_home):
    import json

    (config_root / "settings.json").write_text('{"theme": "dark", "hooks": {}}', encoding="utf-8")
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    installer.install("execute")
    settings = json.loads((config_root / "settings.json").read_text(encoding="utf-8"))
    assert settings.get("theme") == "dark"


def test_execute_writes_manifest(config_root, canonical_root, ds_home):
    from integrations.manifest import read_manifest, MANIFEST_SCHEMA_VERSION

    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    installer.install("execute")
    # One manifest per config root (integrations.manifest.get_manifest_path).
    manifest = read_manifest("claude_code", ds_home, config_root)
    assert manifest is not None
    assert manifest["schema_version"] == MANIFEST_SCHEMA_VERSION
    assert manifest["tool"] == "claude_code"


def test_execute_creates_backup_for_existing_settings(config_root, canonical_root, ds_home):
    (config_root / "settings.json").write_text('{"existing": true}', encoding="utf-8")
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    installer.install("execute")
    backup_dir = ds_home / "backups" / "claude_code"
    backups = list(backup_dir.rglob("settings.json*.bak")) if backup_dir.exists() else []
    assert len(backups) >= 1


def _seed_prior_manifest_with_orphan(config_root, ds_home, orphan_path):
    """Record `orphan_path` as if a prior install wrote it, then create it on disk.

    Mirrors an operator who installed before a mode moved to a different pack: the
    manifest remembers the file, and the file is still physically present.
    """
    from integrations.manifest import build_manifest, compute_hash, write_manifest

    orphan_path.parent.mkdir(parents=True, exist_ok=True)
    orphan_path.write_text("STALE PRE-MOVE CONTENT", encoding="utf-8")
    manifest = build_manifest(
        tool="claude_code",
        scope="user",
        ds_version="0.0.0-test",
        files=[
            {
                "path": str(orphan_path),
                "operation": "create",
                "content_hash": compute_hash("STALE PRE-MOVE CONTENT"),
                "backup_path": None,
            },
            {
                "path": str(config_root / "skills" / "ds-bootstrap" / "SKILL.md"),
                "operation": "create",
                "content_hash": compute_hash("# ds-bootstrap advisory skill."),
                "backup_path": None,
            },
        ],
    )
    write_manifest("claude_code", manifest, ds_home)


def test_plan_does_not_prune_catalog_skill_file(config_root, canonical_root, ds_home):
    orphan = config_root / "skills" / "ds-quality" / "modes" / "database" / "SKILL.md"
    _seed_prior_manifest_with_orphan(config_root, ds_home, orphan)
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    plan = installer.plan()
    delete_targets = {str(op.target) for op in plan.ops if op.op == "delete"}
    assert str(orphan) not in delete_targets


def test_plan_does_not_prune_a_skill_file_canonical_still_produces(
    config_root, canonical_root, ds_home
):
    orphan = config_root / "skills" / "ds-quality" / "modes" / "database" / "SKILL.md"
    _seed_prior_manifest_with_orphan(config_root, ds_home, orphan)
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    plan = installer.plan()
    delete_targets = {str(op.target) for op in plan.ops if op.op == "delete"}
    bootstrap_skill_md = config_root / "skills" / "ds-bootstrap" / "SKILL.md"
    assert str(bootstrap_skill_md) not in delete_targets


def test_execute_preserves_catalog_skill_file(config_root, canonical_root, ds_home):
    orphan = config_root / "skills" / "ds-quality" / "modes" / "database" / "SKILL.md"
    _seed_prior_manifest_with_orphan(config_root, ds_home, orphan)
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    result = installer.install("execute")
    assert orphan.read_text(encoding="utf-8") == "STALE PRE-MOVE CONTENT"
    assert result["skills"]["files_removed"] == 0
    backup_dir = ds_home / "backups" / "claude_code"
    backups = list(backup_dir.rglob("SKILL.md*.bak")) if backup_dir.exists() else []
    assert not backups


def test_execute_preserves_catalog_skill_directories(config_root, canonical_root, ds_home):
    orphan = config_root / "skills" / "ds-quality" / "modes" / "database" / "SKILL.md"
    _seed_prior_manifest_with_orphan(config_root, ds_home, orphan)
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    installer.install("execute")
    assert orphan.parent.exists()
    assert (config_root / "skills" / "ds-quality").exists()
    assert (config_root / "skills").exists()


def test_execute_manifest_no_longer_lists_removed_orphan(config_root, canonical_root, ds_home):
    from integrations.manifest import read_manifest

    orphan = config_root / "skills" / "ds-quality" / "modes" / "database" / "SKILL.md"
    _seed_prior_manifest_with_orphan(config_root, ds_home, orphan)
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    installer.install("execute")
    manifest = read_manifest("claude_code", ds_home, config_root)
    paths = {entry["path"] for entry in manifest["files"]}
    assert str(orphan) not in paths


# --------------------------------------------------------------------------
# A project's own round-table seat, via git_repo_root
# --------------------------------------------------------------------------

_PROJECT_LANE_YAML = """
mode: add
lanes:
  - id: a-project-specific-lane
    seat: PCI Scope
    question: >
      Does this change touch anything in the cardholder data environment?
    signature: >
      A file under payments/ or checkout/ changed with no PCI reviewer sign-off noted
      in the PR body.
    precedent: >
      Filed after an internal audit found three merged PRs touching payment capture
      with no compliance review recorded anywhere.
    measurement: >
      No automatable predicate exists for "touches CDE" without a maintained
      file-ownership map, so this is judgment rather than a detector.
    model: sonnet
    judgment: true
    why: >
      No maintained CDE file-ownership map exists yet to turn this into a detector.
"""

_TWO_PROJECT_SEATS_YAML = _PROJECT_LANE_YAML + """
  - id: a-second-project-specific-lane
    seat: Data Residency
    question: >
      Does this change move data across a declared residency boundary?
    signature: >
      A file under export/ or replication/ changed with no residency reviewer
      sign-off noted in the PR body.
    precedent: >
      Filed after a cross-region replication change shipped with no residency
      review recorded anywhere.
    measurement: >
      No automatable predicate exists for "crosses a residency boundary" without a
      maintained region map, so this is judgment rather than a detector.
    model: sonnet
    judgment: true
    why: >
      No maintained region map exists yet to turn this into a detector.
"""


@pytest.fixture
def project_with_marker(tmp_path):
    root = tmp_path / "a-project"
    root.mkdir()
    (root / ".ds-review-lanes.yml").write_text(_PROJECT_LANE_YAML, encoding="utf-8")
    return root


@pytest.fixture
def project_with_two_seats(tmp_path):
    root = tmp_path / "a-project-with-two-seats"
    root.mkdir()
    (root / ".ds-review-lanes.yml").write_text(_TWO_PROJECT_SEATS_YAML, encoding="utf-8")
    return root


def test_plan_includes_a_project_seat_when_git_repo_root_has_a_marker(
    config_root, canonical_root, ds_home, project_with_marker
):
    installer = ClaudeCodeInstaller(
        config_root,
        "user",
        canonical_root=canonical_root,
        ds_home=ds_home,
        git_repo_root=project_with_marker,
    )
    plan = installer.plan()
    ops = {op.target.name: op for op in plan.ops}
    assert "review-pci-scope.md" in ops
    assert ops["review-pci-scope.md"].op == "create"
    assert ops["review-pci-scope.md"].target == config_root / "agents" / "review-pci-scope.md"


def test_plan_has_no_project_seat_without_git_repo_root(config_root, canonical_root, ds_home):
    installer = ClaudeCodeInstaller(
        config_root, "user", canonical_root=canonical_root, ds_home=ds_home
    )
    plan = installer.plan()
    ops = {op.target.name: op for op in plan.ops}
    assert "review-pci-scope.md" not in ops


def test_plan_has_no_project_seat_when_git_repo_root_has_no_marker(
    config_root, canonical_root, ds_home, tmp_path
):
    bare_root = tmp_path / "no-marker-here"
    bare_root.mkdir()
    installer = ClaudeCodeInstaller(
        config_root,
        "user",
        canonical_root=canonical_root,
        ds_home=ds_home,
        git_repo_root=bare_root,
    )
    plan = installer.plan()
    ops = {op.target.name: op for op in plan.ops}
    assert "review-pci-scope.md" not in ops


def test_execute_writes_the_project_seat_into_the_agents_dir(
    config_root, canonical_root, ds_home, project_with_marker
):
    installer = ClaudeCodeInstaller(
        config_root,
        "user",
        canonical_root=canonical_root,
        ds_home=ds_home,
        git_repo_root=project_with_marker,
    )
    installer.install("execute")
    written = config_root / "agents" / "review-pci-scope.md"
    assert written.is_file()
    assert "name: review-pci-scope" in written.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# --agents on claude_code itself
# --------------------------------------------------------------------------
#
# The subset flag was wired into SpecialistAgentsInstaller and CodexAgentsInstaller
# (the codex/gemini_cli/cursor path) but never into ClaudeCodeInstaller, a separate,
# older installer that globs canonical/agents/ with no filter at all -- so
# `ds integrate install claude_code --agents "one seat"` still installed all nine
# reviewers regardless. Caught by an operator diffing --agents' real behavior across
# tools (codex correctly narrowed; claude_code silently didn't).
#
# The attached catalog fixture carries one reviewer and domain specialist. The
# subset behavior is independent of the repository's optional catalog install.


@pytest.fixture
def reviewer_catalog(tmp_path, monkeypatch):
    catalog = tmp_path / "catalog"
    canonical = catalog / "canonical"
    skill = canonical / "skills" / "ds-bootstrap"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Bootstrap\n", encoding="utf-8")
    agents = canonical / "agents"
    agents.mkdir()
    (agents / "review-finding-integrity.md").write_text(
        "---\nname: review-finding-integrity\nmodel: sonnet\n---\n# Finding integrity\n",
        encoding="utf-8",
    )
    (agents / "accessibility-expert.md").write_text("# Accessibility expert\n", encoding="utf-8")
    (catalog / "packs.yaml").write_text("schema_version: 2\npacks: {}\n", encoding="utf-8")
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(catalog))
    return canonical


def test_agents_subset_installs_only_that_reviewer_on_claude_code(
    config_root, ds_home, reviewer_catalog
):
    installer = ClaudeCodeInstaller(
        config_root, "user", ds_home=ds_home, agents=["Finding integrity"]
    )
    plan = installer.plan()
    reviewer_names = {op.target.name for op in plan.ops if op.target.name.startswith("review-")}
    assert reviewer_names == {"review-finding-integrity.md"}


def test_agents_subset_does_not_install_catalog_domain_specialists(
    config_root, ds_home, reviewer_catalog
):
    """Selecting a reviewer does not silently select unrelated catalog agents."""
    installer_full = ClaudeCodeInstaller(config_root, "user", ds_home=ds_home)
    full_plan = installer_full.plan()
    domain_specialist_names = {
        op.target.name
        for op in full_plan.ops
        if "agents" in op.target.parts and not op.target.name.startswith("review-")
    }
    assert domain_specialist_names == set()

    installer_subset = ClaudeCodeInstaller(
        config_root, "user", ds_home=ds_home, agents=["Finding integrity"]
    )
    subset_plan = installer_subset.plan()
    subset_domain_names = {
        op.target.name
        for op in subset_plan.ops
        if "agents" in op.target.parts and not op.target.name.startswith("review-")
    }
    assert subset_domain_names == set()


def test_agents_subset_can_also_name_a_project_seat_on_claude_code(
    config_root, canonical_root, ds_home, project_with_marker
):
    installer = ClaudeCodeInstaller(
        config_root,
        "user",
        canonical_root=canonical_root,
        ds_home=ds_home,
        git_repo_root=project_with_marker,
        agents=["PCI Scope"],
    )
    plan = installer.plan()
    reviewer_names = {op.target.name for op in plan.ops if op.target.name.startswith("review-")}
    assert reviewer_names == {"review-pci-scope.md"}


def test_agents_subset_with_an_unknown_name_raises_at_construction(config_root, ds_home):
    with pytest.raises(ValueError, match="unknown"):
        ClaudeCodeInstaller(config_root, "user", ds_home=ds_home, agents=["Not A Real Seat"])


def test_agents_subset_excludes_a_project_s_other_seat(
    config_root, canonical_root, ds_home, project_with_two_seats
):
    """Two project seats exist; naming one must not pull in the other -- the case a
    single-project-seat fixture can't distinguish from "the filter did nothing"."""
    installer = ClaudeCodeInstaller(
        config_root,
        "user",
        canonical_root=canonical_root,
        ds_home=ds_home,
        git_repo_root=project_with_two_seats,
        agents=["PCI Scope"],
    )
    plan = installer.plan()
    reviewer_names = {op.target.name for op in plan.ops if op.target.name.startswith("review-")}
    assert reviewer_names == {"review-pci-scope.md"}
