"""Studio's provider adapter must not install a Git pre-push hook."""

from __future__ import annotations

from pathlib import Path

from integrations.installer.claude_code import ClaudeCodeInstaller


def test_plan_omits_git_hook_even_when_repo_is_supplied(tmp_path: Path):
    config_root = tmp_path / "claude"
    config_root.mkdir()
    repo = tmp_path / "repo"
    (repo / ".git" / "hooks").mkdir(parents=True)
    installer = ClaudeCodeInstaller(
        config_root, "user", ds_home=tmp_path / "home", git_repo_root=repo
    )

    plan = installer.plan()

    hook = repo / ".git" / "hooks" / "pre-push"
    assert all(op.target != hook or op.source_content is None for op in plan.ops)


def test_install_does_not_write_git_hook(tmp_path: Path):
    config_root = tmp_path / "claude"
    config_root.mkdir()
    repo = tmp_path / "repo"
    (repo / ".git" / "hooks").mkdir(parents=True)
    installer = ClaudeCodeInstaller(
        config_root, "user", ds_home=tmp_path / "home", git_repo_root=repo
    )

    installer.install("execute")

    assert not (repo / ".git" / "hooks" / "pre-push").exists()
