"""ds integrate command group — AI tool integration management."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from interfaces.cli.cli_utils import _print

# ---------------------------------------------------------------------------
# Parser registration
# ---------------------------------------------------------------------------

_CONFIG_ROOT_HELP = (
    "Claude Code config root to install into (repeatable). Each root is installed as a "
    "user-scope root with its own manifest, and no git pre-push hook is written. Without "
    "it the root is resolved in this order: ./.claude in the working directory (project "
    "scope), CLAUDE_CONFIG_DIR, the active Dream Studio profile's claude_config_dir, "
    "~/.claude; the chosen root and the reason are printed first, and a pre-push hook "
    "goes into the working directory's repository."
)


def register(subcommands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Attach the ``integrate`` subparser tree to *subcommands*."""
    from integrations.detector import SUPPORTED_TOOLS as _SUPPORTED_TOOLS

    integrate = subcommands.add_parser(
        "integrate", help="Manage AI tool integrations (detect, install, doctor)"
    )
    integrate_sub = integrate.add_subparsers(dest="integrate_command", required=True)

    integrate_sub.add_parser("detect", help="List detected AI tools and their config roots")
    integrate_sub.add_parser("status", help="One-line integration health summary per tool")

    integrate_doctor = integrate_sub.add_parser(
        "doctor", help="Full health report for a specific tool"
    )
    integrate_doctor.add_argument("tool", nargs="?", default="claude_code")

    integrate_plan = integrate_sub.add_parser(
        "plan", help="Print the dry-run file operation plan for a tool"
    )
    integrate_plan.add_argument("tool", choices=list(_SUPPORTED_TOOLS))
    integrate_plan.add_argument("--scope", choices=["user", "project"], default=None)
    integrate_plan.add_argument(
        "--config-root", action="append", default=None, help=_CONFIG_ROOT_HELP
    )

    integrate_install = integrate_sub.add_parser(
        "install", help="Install integration for a tool (requires --dry-run or --execute)"
    )
    integrate_install.add_argument("tool", choices=list(_SUPPORTED_TOOLS))
    integrate_install.add_argument("--scope", choices=["user", "project"], default=None)
    integrate_install.add_argument(
        "--config-root", action="append", default=None, help=_CONFIG_ROOT_HELP
    )
    integrate_install.add_argument(
        "--purge-retired-hooks",
        action="store_true",
        help=(
            "Delete the hook files an earlier files-mode install copied under the root's "
            "hooks/ directory, including the stubs left in their place. Only once every "
            "Claude Code session started before the move to the installed app has ended: "
            "such a session still calls those paths."
        ),
    )
    integrate_install.add_argument(
        "--agents",
        default=None,
        help=(
            "Install only this comma-separated subset of the round table's reviewers"
            " onto this tool (each entry a seat name, e.g. 'Finding integrity', or an"
            " agent slug, e.g. review-finding-integrity), instead of all nine. Lets a"
            " genuinely mixed roster -- nine seats on one tool, one on another -- be"
            " installed as two separate calls, since each call still installs every"
            " tool's own DIFFERENT subset onto that one target. Every other agent"
            " profile a tool installs (Dream Studio's domain specialists, on"
            " claude_code; AGENTS.md, on a tool with no specialist_agent_format) is"
            " unaffected -- this only ever narrows the reviewer seats."
        ),
    )
    install_mode_group = integrate_install.add_mutually_exclusive_group()
    install_mode_group.add_argument(
        "--dry-run", action="store_true", default=False, help="Simulate; writes nothing"
    )
    install_mode_group.add_argument(
        "--execute", action="store_true", default=False, help="Write files"
    )


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def dispatch(
    args: argparse.Namespace,
    *,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    from integrations.detector import detect_all, detect_claude_code
    from integrations.health import doctor
    from integrations.installer.base import RefusalError
    from integrations.installer.claude_code import ClaudeCodeInstaller
    from integrations.manifest import get_ds_home

    from core.config.catalog import content_root

    catalog = content_root(source_root)
    canonical_root = catalog / "canonical" if catalog is not None else None
    ds_home = dream_studio_home or get_ds_home()

    if args.integrate_command == "detect":
        tools = detect_all()
        return _print(
            {
                "model_name": "dream_studio_integrate_detect",
                "derived_view": True,
                "primary_authority": False,
                "tools": [
                    {"tool_id": t.tool_id, "scope": t.scope, "config_root": str(t.config_root)}
                    for t in tools
                ],
            }
        )

    if args.integrate_command == "status":
        tools = detect_all()
        statuses: list[dict[str, Any]] = []
        for t in tools:
            result = doctor(
                t.tool_id,
                t.config_root,
                ds_home=ds_home,
                canonical_root=canonical_root,
            )
            statuses.append(
                {
                    "tool_id": t.tool_id,
                    "scope": t.scope,
                    "state": result["state"],
                }
            )
        return _print(
            {
                "model_name": "dream_studio_integrate_status",
                "derived_view": True,
                "primary_authority": False,
                "tools": statuses,
            }
        )

    if args.integrate_command == "doctor":
        tool_id = getattr(args, "tool", "claude_code")
        scope = getattr(args, "scope", None)
        detected = detect_claude_code(scope_override=scope)
        result = doctor(
            detected.tool_id,
            detected.config_root,
            ds_home=ds_home,
            canonical_root=canonical_root,
        )
        return _print(
            {
                "model_name": "dream_studio_integrate_doctor",
                "derived_view": True,
                "primary_authority": False,
                **result,
            }
        )

    if args.integrate_command == "plan":
        scope = getattr(args, "scope", None)
        config_roots = getattr(args, "config_root", None)
        if config_roots:
            plans = []
            for root in config_roots:
                installer = ClaudeCodeInstaller(
                    Path(root).expanduser().resolve(),
                    "user",
                    canonical_root=canonical_root,
                    ds_home=ds_home,
                )
                plans.append(
                    {
                        "config_root": str(installer.config_root),
                        "hook_mode": installer.hook_mode,
                        "plan": installer.plan().summary(),
                    }
                )
            return _print(
                {
                    "model_name": "dream_studio_integrate_plan",
                    "derived_view": True,
                    "primary_authority": False,
                    "tool": "claude_code",
                    "plans": plans,
                }
            )
        detected = detect_claude_code(scope_override=scope)
        installer = ClaudeCodeInstaller(
            detected.config_root,
            detected.scope,
            canonical_root=canonical_root,
            ds_home=ds_home,
        )
        plan = installer.plan()
        return _print(
            {
                "model_name": "dream_studio_integrate_plan",
                "derived_view": True,
                "primary_authority": False,
                "tool": "claude_code",
                "scope": detected.scope,
                "config_root": str(detected.config_root),
                "plan": plan.summary(),
            }
        )

    if args.integrate_command == "install":
        scope = getattr(args, "scope", None)
        dry_run = getattr(args, "dry_run", False)
        execute = getattr(args, "execute", False)

        if not dry_run and not execute:
            raise RefusalError(
                "ds integrate install requires --dry-run or --execute. "
                "Use --dry-run to simulate, --execute to write files."
            )

        mode = "dry_run" if dry_run else "execute"
        agents_arg = getattr(args, "agents", None)
        agents = [a.strip() for a in agents_arg.split(",") if a.strip()] if agents_arg else None

        # Phase 20: native-AGENTS.md tools use the generic installer (AGENTS.md only,
        # no hooks/skills). Claude Code keeps its dedicated installer below.
        tool_id = getattr(args, "tool", "claude_code")
        if tool_id != "claude_code":
            from integrations.installer.agents_target import AgentsTargetInstaller
            from integrations.targets.registry import get_target_spec

            installer = AgentsTargetInstaller(
                tool_id,
                project_root=Path.cwd(),
                canonical_root=canonical_root,
                scope=scope,
            )
            result = installer.install(mode)

            # The round table's compiled reviewers, for a tool that can host them --
            # codex, gemini_cli and cursor, verified 2026-09 (see integrations/targets/
            # registry.py). Additive to the AGENTS.md install above, not a replacement:
            # a tool with no declared specialist_agent_format (windsurf, aider) simply
            # gets AGENTS.md alone, same as before this capability existed. --agents
            # narrows which of the nine land here; see resolve_agent_names for how an
            # entry is matched.
            spec = get_target_spec(tool_id)
            if spec.specialist_agent_format == "md_frontmatter":
                from integrations.installer.specialist_agents_target import (
                    SpecialistAgentsInstaller,
                )

                specialist_installer = SpecialistAgentsInstaller(
                    tool_id, project_root=Path.cwd(), agents=agents, scope=scope
                )
                result["specialist_agents"] = specialist_installer.install(mode)
            elif spec.specialist_agent_format == "toml":
                from integrations.installer.specialist_agents_codex_target import (
                    CodexAgentsInstaller,
                )

                codex_installer = CodexAgentsInstaller(
                    project_root=Path.cwd(), agents=agents, scope=scope
                )
                result["specialist_agents"] = codex_installer.install(mode)

            return _print(
                {
                    "model_name": "dream_studio_integrate_install",
                    "derived_view": True,
                    "primary_authority": False,
                    "tool": tool_id,
                    **result,
                }
            )

        config_roots = getattr(args, "config_root", None)
        if config_roots:
            # Explicit roots: nothing is guessed from the working directory, and no git
            # pre-push hook is written (that is a Dream Studio repository's own dev gate,
            # not part of installing Dream Studio into a Claude Code identity).
            installs = []
            for root in config_roots:
                installer = ClaudeCodeInstaller(
                    Path(root).expanduser().resolve(),
                    "user",
                    canonical_root=canonical_root,
                    ds_home=ds_home,
                    git_repo_root=None,
                    agents=agents,
                    purge_retired_hooks=getattr(args, "purge_retired_hooks", False),
                )
                installs.append(installer.install(mode))
            return _print(
                {
                    "model_name": "dream_studio_integrate_install",
                    "derived_view": True,
                    "primary_authority": False,
                    "tool": "claude_code",
                    "ok": all(r.get("ok") for r in installs),
                    "installs": installs,
                }
            )

        detected = detect_claude_code(scope_override=scope)
        # Say which root and why, before writing: the root is resolved, not given.
        print(
            f"[dream-studio] Claude Code root: {detected.config_root} ({detected.reason}). "
            "Pass --config-root <path> to install into a specific root.",
            file=sys.stderr,
        )
        # B.3: install the git pre-push hook into the cwd's repo (if any).
        # Tests do NOT pass cwd, so the operator's real .git/hooks/ is untouched.
        cwd = Path.cwd()
        git_repo_root = cwd if (cwd / ".git").is_dir() else None
        # Read skip_hook_install from ~/.dream-studio/config.json if present.
        _skip_hook = False
        try:
            from core.config.paths import home_dir

            _cfg_path = (ds_home or home_dir()) / "config.json"
            if _cfg_path.is_file():
                import json as _json

                _skip_hook = bool(
                    _json.loads(_cfg_path.read_text(encoding="utf-8")).get(
                        "skip_hook_install", False
                    )
                )
        except Exception:
            pass
        installer = ClaudeCodeInstaller(
            detected.config_root,
            detected.scope,
            canonical_root=canonical_root,
            ds_home=ds_home,
            git_repo_root=git_repo_root,
            skip_hook_install=_skip_hook,
            agents=agents,
            purge_retired_hooks=getattr(args, "purge_retired_hooks", False),
        )
        result = installer.install(mode)
        return _print(
            {
                "model_name": "dream_studio_integrate_install",
                "derived_view": True,
                "primary_authority": False,
                **result,
                "config_root": str(detected.config_root),
                "config_root_reason": detected.reason,
            }
        )

    raise RuntimeError(f"Unknown integrate subcommand: {args.integrate_command}")
