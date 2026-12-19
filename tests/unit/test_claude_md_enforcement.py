"""CLAUDE.md operator-guidance compiler tests.

Tests that compile_pack() generates a CLAUDE.md whose first section is the
operator-guidance block: the `ds` CLI is the authority door, and the text says
plainly that it does not itself enforce anything.
No live config writes; all assertions are against the compiled string.
"""

from __future__ import annotations

from pathlib import Path

from integrations.compiler.claude_code import _ENFORCEMENT_BLOCK, _build_claude_md, compile_pack

REPO_ROOT = Path(__file__).resolve().parents[2]

_HEADING = "# DREAM STUDIO — OPERATOR GUIDANCE"

# The block once told agents to call these as MCP functions or skills. They are not
# the operator interface any more; the `ds` CLI is.
_RETIRED_CALLS = (
    "start_work_order",
    "close_work_order",
    "get_next_work_order",
    "mark_task_done",
    "set_active_project",
    "get_project_list",
    "ds-project:resume",
)


# ── enforcement block content ─────────────────────────────────────────────────


def test_enforcement_block_starts_with_operator_guidance_heading() -> None:
    assert _ENFORCEMENT_BLOCK.startswith(_HEADING)


def test_enforcement_block_names_the_cli_commands_for_the_work_order_lifecycle() -> None:
    for command in (
        "ds project state",
        "ds project next <project_id>",
        "ds work-order start <id>",
        "ds work-order tasks <id>",
        "ds work-order task-done <wo> <task>",
        "ds work-order review <id>",
        "ds work-order close <id>",
    ):
        assert command in _ENFORCEMENT_BLOCK, command


def test_enforcement_block_contains_module_boundary_reference() -> None:
    assert "module boundary" in _ENFORCEMENT_BLOCK


def test_enforcement_block_does_not_claim_to_be_a_gate() -> None:
    """The block must not promise enforcement the host tool may not provide."""
    assert "these instructions do not create a gate" in _ENFORCEMENT_BLOCK
    assert "Source-edit hooks observe edits; they do not deny edits" in _ENFORCEMENT_BLOCK


def test_enforcement_block_does_not_use_retired_calls() -> None:
    for retired in _RETIRED_CALLS:
        assert retired not in _ENFORCEMENT_BLOCK, retired


def test_enforcement_block_keeps_the_force_prohibition() -> None:
    assert "Do not use `--force` without operator approval" in _ENFORCEMENT_BLOCK.replace("\n", " ")


# ── _build_claude_md ──────────────────────────────────────────────────────────


def test_build_claude_md_starts_with_enforcement_block(tmp_path: Path) -> None:
    """Generated CLAUDE.md must begin with the enforcement block."""
    projection = tmp_path / "CLAUDE.md"
    projection.write_text("# Adapter Projection\nsome content\n")
    packs_yaml = tmp_path / "packs.yaml"
    packs_yaml.write_text("schema_version: 2\npacks: {}\n")
    result = _build_claude_md(projection, tmp_path, packs_yaml)
    assert result.startswith(_HEADING)


def test_build_claude_md_enforcement_appears_before_projection(tmp_path: Path) -> None:
    """Enforcement block precedes adapter projection content."""
    marker = "# ADAPTER CONTENT SENTINEL"
    projection = tmp_path / "CLAUDE.md"
    projection.write_text(f"{marker}\n")
    packs_yaml = tmp_path / "packs.yaml"
    packs_yaml.write_text("schema_version: 2\npacks: {}\n")
    result = _build_claude_md(projection, tmp_path, packs_yaml)
    enforcement_pos = result.index(_HEADING)
    projection_pos = result.index(marker)
    assert enforcement_pos < projection_pos


def test_build_claude_md_missing_projection_still_returns_enforcement(tmp_path: Path) -> None:
    """If adapter projection file is missing, still returns enforcement block."""
    missing = tmp_path / "no-such-file.md"
    packs_yaml = tmp_path / "packs.yaml"
    packs_yaml.write_text("schema_version: 2\npacks: {}\n")
    result = _build_claude_md(missing, tmp_path, packs_yaml)
    assert _HEADING in result


# ── compile_pack output ───────────────────────────────────────────────────────


def test_compiled_pack_includes_claude_md_key() -> None:
    pack = compile_pack()
    assert "CLAUDE.md" in pack["files"]


def test_compiled_claude_md_contains_operator_guidance_section() -> None:
    pack = compile_pack()
    claude_md = pack["files"]["CLAUDE.md"]
    assert _HEADING in claude_md


def test_compiled_claude_md_operator_guidance_is_first() -> None:
    """The guidance block must be the very top of the compiled file."""
    pack = compile_pack()
    claude_md = pack["files"]["CLAUDE.md"]
    assert claude_md.startswith(_HEADING), (
        f"Expected the guidance block at the very top. Preamble was: "
        f"{claude_md[: claude_md.index(_HEADING)]!r}"
    )


def test_compiled_claude_md_names_the_cli_lifecycle_commands() -> None:
    claude_md = compile_pack()["files"]["CLAUDE.md"]
    assert "ds work-order start <id>" in claude_md
    assert "ds work-order close <id>" in claude_md
    assert "ds project next <project_id>" in claude_md
    assert "module boundary" in claude_md


def test_compiled_claude_md_does_not_use_retired_calls() -> None:
    claude_md = compile_pack()["files"]["CLAUDE.md"]
    for retired in _RETIRED_CALLS:
        assert retired not in claude_md, retired


# ── project identity ──────────────────────────────────────────────────────────


def test_compiled_claude_md_resolves_the_project_from_the_workspace_marker() -> None:
    """The guidance resolves the project from the workspace marker rather than trusting
    the globally active project, which may belong to a different workspace."""
    claude_md = compile_pack()["files"]["CLAUDE.md"]
    assert ".dream-studio-project" in claude_md
    assert "Do not assume the globally active project matches this workspace" in claude_md.replace(
        "\n", " "
    )
