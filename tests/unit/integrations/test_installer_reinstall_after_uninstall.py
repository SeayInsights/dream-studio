"""An adapter reinstall retires former Studio files without taking catalog ownership."""

from __future__ import annotations

import json
from pathlib import Path

from integrations.installer.claude_code import ClaudeCodeInstaller
from integrations.manifest import compute_hash, write_manifest


def _commands(settings: Path) -> list[str]:
    data = json.loads(settings.read_text(encoding="utf-8"))
    return [h["command"] for es in data.get("hooks", {}).values() for e in es for h in e["hooks"]]


def test_reinstall_removes_studio_hooks_and_preserves_foreign_hook(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "root"
    (home / "state").mkdir(parents=True)
    root.mkdir()
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(home))
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(home / "state" / "studio.db"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root))
    studio = "python -I -X utf8 -m runtime.dispatch.hooks Stop"
    foreign = "python -m operator_tool Stop"
    settings = {
        "theme": "dark",
        "hooks": {"Stop": [{"hooks": [{"command": studio}, {"command": foreign}]}]},
    }
    (root / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

    ClaudeCodeInstaller(root, "user", ds_home=home, hook_mode="module").install("execute")
    assert _commands(root / "settings.json") == [foreign]

    ClaudeCodeInstaller(root, "user", ds_home=home, hook_mode="module").install("execute")
    assert _commands(root / "settings.json") == [foreign]
    assert json.loads((root / "settings.json").read_text(encoding="utf-8"))["theme"] == "dark"


def test_reinstall_retires_only_unchanged_manifest_owned_git_hook(tmp_path, monkeypatch):
    home, root, repo = tmp_path / "home", tmp_path / "root", tmp_path / "repo"
    root.mkdir()
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True)
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(home))
    hook = hooks / "pre-push"
    hook.write_text("old Studio hook\n", encoding="utf-8")
    write_manifest(
        "claude_code",
        {
            "files": [
                {
                    "path": str(hook),
                    "operation": "create",
                    "content_hash": compute_hash(hook.read_bytes()),
                }
            ]
        },
        home,
        root,
    )

    result = ClaudeCodeInstaller(
        root, "user", ds_home=home, git_repo_root=repo, hook_mode="module"
    ).install("execute")
    assert not hook.exists()
    deleted = next(row for row in result["files_written"] if row["path"] == str(hook))
    assert Path(deleted["backup_path"]).read_text(encoding="utf-8") == "old Studio hook\n"

    hook.write_text("operator hook\n", encoding="utf-8")
    ClaudeCodeInstaller(root, "user", ds_home=home, git_repo_root=repo, hook_mode="module").install(
        "execute"
    )
    assert hook.read_text(encoding="utf-8") == "operator hook\n"


def test_catalog_skill_edited_on_disk_is_not_rewritten_by_studio(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "root"
    (home / "state").mkdir(parents=True)
    root.mkdir()
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(home))
    catalog = tmp_path / "catalog"
    skill_source = catalog / "canonical" / "skills" / "ds-bootstrap"
    skill_source.mkdir(parents=True)
    (skill_source / "SKILL.md").write_text("# Bootstrap\n", encoding="utf-8")
    (catalog / "packs.yaml").write_text("schema_version: 2\npacks: {}\n", encoding="utf-8")
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(catalog))
    skill = root / "skills" / "ds-bootstrap" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("catalog-selected version\n", encoding="utf-8")
    ClaudeCodeInstaller(root, "user", ds_home=home, hook_mode="module").install("execute")
    skill.write_text("catalog-updated version\n", encoding="utf-8")
    ClaudeCodeInstaller(root, "user", ds_home=home, hook_mode="module").install("execute")
    assert skill.read_text(encoding="utf-8") == "catalog-updated version\n"


def test_studio_reinstall_preserves_catalog_workflow_contract(tmp_path, monkeypatch):
    """Studio's installer must not take ownership of catalog skill support files."""
    from unittest.mock import patch

    canonical = tmp_path / "canonical"
    for name in ("ds-bootstrap", "workflow"):
        (canonical / "skills" / name).mkdir(parents=True)
        (canonical / "skills" / name / "SKILL.md").write_text(f"# {name}", encoding="utf-8")
    contract = tmp_path / "docs" / "contracts" / "workflow-contract.md"
    contract.parent.mkdir(parents=True)
    contract.write_text("# Workflow contract\n", encoding="utf-8")
    root = tmp_path / "root"
    root.mkdir()
    target = root / "skills" / "ds-workflow" / "docs" / "contracts" / "workflow-contract.md"
    target.parent.mkdir(parents=True)
    target.write_text("catalog-owned contract\n", encoding="utf-8")
    with patch("integrations.installer.claude_code_launcher._write_path_to_profile") as prof:
        prof.return_value = {"profile": "x", "action": "skipped"}
        for _ in range(2):
            ClaudeCodeInstaller(
                root, "user", canonical_root=canonical, ds_home=tmp_path / "home"
            ).install("execute")
            assert target.read_text(encoding="utf-8") == "catalog-owned contract\n"


def test_upgrade_retires_only_unmodified_studio_owned_content(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(home))
    paths = {
        "skill": root / "skills" / "old-studio" / "SKILL.md",
        "agent": root / "agents" / "old-studio.md",
        "edited": root / "skills" / "edited" / "SKILL.md",
        "catalog": root / "skills" / "catalog" / "SKILL.md",
        "outside": tmp_path / "outside.md",
    }
    for path in paths.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("former Studio content\n", encoding="utf-8")
    rows = [
        {"path": str(path), "operation": "create", "content_hash": compute_hash(path.read_bytes())}
        for path in paths.values()
    ]
    paths["edited"].write_text("operator edit\n", encoding="utf-8")
    (root / ".dream-catalog-claude.json").write_text(
        json.dumps(
            {"files": {"skills/catalog/SKILL.md": compute_hash(paths["catalog"].read_bytes())}}
        ),
        encoding="utf-8",
    )
    write_manifest("claude_code", {"files": rows}, home, root)

    result = ClaudeCodeInstaller(root, "user", ds_home=home, hook_mode="module").install("execute")

    for name in ("skill", "agent"):
        assert not paths[name].exists()
        deleted = next(row for row in result["files_written"] if row["path"] == str(paths[name]))
        assert deleted["op"] == "delete"
        assert Path(deleted["backup_path"]).read_text(encoding="utf-8") == "former Studio content\n"
    for name in ("edited", "catalog", "outside"):
        assert paths[name].is_file()


def test_upgrade_waits_for_catalog_ownership_journal(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(home))
    target = root / "skills" / "old-studio" / "SKILL.md"
    target.parent.mkdir(parents=True)
    target.write_text("former Studio content\n", encoding="utf-8")
    write_manifest(
        "claude_code",
        {
            "files": [
                {
                    "path": str(target),
                    "operation": "create",
                    "content_hash": compute_hash(target.read_bytes()),
                }
            ]
        },
        home,
        root,
    )
    journal = root / ".dream-catalog-claude.json"
    journal.write_text("not-json", encoding="utf-8")
    installer = ClaudeCodeInstaller(root, "user", ds_home=home, hook_mode="module")
    assert not any(op.target == target and op.op == "delete" for op in installer.plan().ops)
    journal.unlink()
    (root / ".dream-catalog-claude.pending.json").write_text("{}", encoding="utf-8")
    assert not any(op.target == target and op.op == "delete" for op in installer.plan().ops)
