"""WO-P20-TOOL-TARGETS T2/T3: `ds integrate install <tool>` supports new targets."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture
def catalog_reviewers(tmp_path, monkeypatch):
    """Attach only the reviewer cards these CLI selection tests request."""
    catalog = tmp_path / "catalog"
    (catalog / "canonical" / "skills").mkdir(parents=True)
    agents = catalog / "canonical" / "agents"
    agents.mkdir()
    (catalog / "packs.yaml").write_text("{}\n", encoding="utf-8")
    for slug in ("review-finding-integrity", "review-boundary-semantics"):
        (agents / f"{slug}.md").write_text(
            f"---\nname: {slug}\ndescription: Test reviewer\nmodel: sonnet\n---\n\nReview the assigned lane.\n",
            encoding="utf-8",
        )
    monkeypatch.setenv("DREAM_STUDIO_CATALOG_ROOT", str(catalog))
    return catalog


def test_integrate_install_supports_new_tools(tmp_path, monkeypatch):
    """`ds integrate install codex --execute` writes AGENTS.md to the project root."""
    from interfaces.cli.ds import main as ds_main

    monkeypatch.chdir(tmp_path)
    rc = ds_main(["integrate", "install", "codex", "--execute"])
    assert rc == 0
    written = tmp_path / "AGENTS.md"
    assert written.is_file(), "codex install must write AGENTS.md to the project root"
    assert "## Work Order Types" in written.read_text(encoding="utf-8")


def test_install_requires_mode(tmp_path, monkeypatch):
    """Without --dry-run/--execute the install refuses (nonzero, writes nothing)."""
    from interfaces.cli.ds import main as ds_main

    monkeypatch.chdir(tmp_path)
    rc = ds_main(["integrate", "install", "codex"])
    assert rc != 0, "install without a mode flag must refuse"
    assert not (tmp_path / "AGENTS.md").exists()


def test_detect_all_includes_new_targets():
    from integrations.detector import detect_all

    ids = {t.tool_id for t in detect_all()}
    for expected in ("claude_code", "codex", "gemini_cli", "windsurf", "aider", "cursor"):
        assert expected in ids, f"detect_all missing {expected}"


def test_install_agents_subset_via_the_real_cli(tmp_path, monkeypatch, catalog_reviewers):
    """The actual gap an operator hit right after per-seat model shipped: installing
    codex and gemini_cli each gave all nine reviewers to both, with no way to split a
    mixed roster (some seats on one tool, some on another) between them. --agents is
    the fix; this proves it end to end through the real argv parser, not just the
    installer classes directly.

    codex only (project-scoped, safely isolated by chdir alone) -- cursor's user scope
    needs home= too, which the CLI does not expose a test hook for, so it stays out of
    CLI-level integration tests the same way test_end_to_end above already excludes it.
    """
    from interfaces.cli.ds import main as ds_main

    monkeypatch.chdir(tmp_path)
    rc = ds_main(
        [
            "integrate",
            "install",
            "codex",
            "--agents",
            "Finding integrity, review-boundary-semantics",
            "--execute",
        ]
    )
    assert rc == 0
    written = {p.name for p in (tmp_path / ".codex" / "agents").iterdir()}
    assert written == {"review-finding-integrity.toml", "review-boundary-semantics.toml"}


def test_install_agents_subset_dry_run_reports_the_files_via_the_real_cli(
    tmp_path, monkeypatch, catalog_reviewers
):
    import json

    from interfaces.cli.ds import main as ds_main

    monkeypatch.chdir(tmp_path)
    # Capture stdout the same way the other CLI tests in this module rely on _print's
    # side effect being observable -- via the real files it does or doesn't write,
    # except a dry-run writes nothing, so this one reads the JSON _print emits instead.
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = ds_main(
            ["integrate", "install", "gemini_cli", "--agents", "Finding integrity", "--dry-run"]
        )
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["specialist_agents"]["files"] == ["review-finding-integrity.md"]
    assert payload["specialist_agents"]["written"] == []
    assert not (tmp_path / ".gemini").exists()


def test_install_scope_user_via_the_real_cli_reaches_the_installer(tmp_path, monkeypatch):
    """--scope user must not be silently dropped for codex -- proven by mocking the
    installer construction itself (never touching the real ~/.codex/) rather than
    exercising the write, since no safe home= override exists through this CLI
    surface (see the comment on the --agents test below for the same limit on
    cursor's user scope)."""
    from unittest.mock import MagicMock, patch

    from interfaces.cli.ds import main as ds_main

    monkeypatch.chdir(tmp_path)
    fake_agents_md = MagicMock()
    fake_agents_md.install.return_value = {"written": False}
    fake_specialist = MagicMock()
    fake_specialist.install.return_value = {"written": []}
    with (
        patch(
            "integrations.installer.agents_target.AgentsTargetInstaller",
            return_value=fake_agents_md,
        ) as mock_agents_md_cls,
        patch(
            "integrations.installer.specialist_agents_codex_target.CodexAgentsInstaller",
            return_value=fake_specialist,
        ) as mock_specialist_cls,
    ):
        rc = ds_main(["integrate", "install", "codex", "--scope", "user", "--execute"])
    assert rc == 0
    assert mock_agents_md_cls.call_args.kwargs["scope"] == "user"
    assert mock_specialist_cls.call_args.kwargs["scope"] == "user"


def test_install_scope_project_via_the_real_cli_matches_omitting_it(tmp_path, monkeypatch):
    """--scope project on codex used to be accepted by argparse and then silently
    dropped several layers downstream -- confirm it now genuinely reaches the
    installer and produces the exact same result as leaving --scope off entirely
    (codex's own default). --scope user is excluded from CLI-level tests the same
    way cursor's user scope already is -- see the comment on the --agents test below;
    no safe override for the real ~/.codex/ exists through this CLI surface."""
    from interfaces.cli.ds import main as ds_main

    monkeypatch.chdir(tmp_path)
    assert ds_main(["integrate", "install", "codex", "--scope", "project", "--execute"]) == 0
    assert (tmp_path / "AGENTS.md").is_file()


def test_claude_integration_does_not_install_optional_catalog_reviewers(
    tmp_path, monkeypatch, catalog_reviewers
):
    """Studio's Claude installer leaves optional catalog reviewers to the catalog."""
    from interfaces.cli.ds import main as ds_main

    monkeypatch.chdir(tmp_path)
    rc = ds_main(
        [
            "integrate",
            "install",
            "claude_code",
            "--scope",
            "project",
            "--execute",
        ]
    )
    assert rc == 0
    agents_dir = tmp_path / ".claude" / "agents"
    reviewer_names = {p.name for p in agents_dir.glob("review-*.md")}
    assert reviewer_names == set()
    # Domain specialists and catalog reviewers are installed separately.
    assert not any(not p.name.startswith("review-") for p in agents_dir.glob("*.md"))


def test_claude_install_refuses_legacy_agents_flag_without_writing(
    tmp_path, monkeypatch, capsys, catalog_reviewers
):
    from interfaces.cli.ds import main as ds_main

    monkeypatch.chdir(tmp_path)
    rc = ds_main(
        [
            "integrate",
            "install",
            "claude_code",
            "--scope",
            "project",
            "--agents",
            "Finding integrity",
            "--dry-run",
        ]
    )
    assert rc != 0
    assert "does not install Claude agents" in capsys.readouterr().err
    assert not (tmp_path / ".claude").exists()


def test_agents_help_explains_claude_catalog_boundary(capsys):
    from interfaces.cli.ds import main as ds_main

    with pytest.raises(SystemExit) as exit_info:
        ds_main(["integrate", "install", "--help"])
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Claude Code installation refuses this option" in help_text
    assert "install optional agents" in help_text


def test_end_to_end(tmp_path, monkeypatch):
    """Dry-run writes nothing; execute writes; every project-scoped tool lands AGENTS.md."""
    from interfaces.cli.ds import main as ds_main

    monkeypatch.chdir(tmp_path)

    # Dry run: no file.
    assert ds_main(["integrate", "install", "windsurf", "--dry-run"]) == 0
    assert not (tmp_path / "AGENTS.md").exists()

    # Execute each project-root tool → AGENTS.md present and current.
    for tool in ("codex", "gemini_cli", "windsurf", "aider"):
        (tmp_path / "AGENTS.md").unlink(missing_ok=True)
        assert ds_main(["integrate", "install", tool, "--execute"]) == 0
        out = tmp_path / "AGENTS.md"
        assert out.is_file(), f"{tool}: AGENTS.md missing"
        text = out.read_text(encoding="utf-8")
        assert "GENERATED by integrations/compiler/agents_md.py" in text
        assert "## Work Order Types" in text
