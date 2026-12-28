"""ds grader command group — inspect grader provider selection (WO-GRADER-PROFILE-REGISTRY).

``ds grader profiles`` prints, for each of the four grader roles, which provider will grade
that role under the current env + config — so an operator can inspect the mapping BEFORE
running verify. Read-only; no provider is spawned.

``ds grader probe`` asks each distinct provider one trivial question and says whether it
answered and, if not, why -- the same check verify makes before its long run.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from interfaces.cli.cli_utils import _print


def register(subcommands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Attach the ``grader`` subparser tree to *subcommands*."""
    grader_cmd = subcommands.add_parser("grader", help="Inspect grader provider selection")
    grader_sub = grader_cmd.add_subparsers(dest="grader_command", required=True)

    profiles_cmd = grader_sub.add_parser(
        "profiles", help="Print which provider will grade each role (role -> provider)"
    )
    profiles_cmd.add_argument(
        "--grader-profile",
        dest="grader_profile",
        default=None,
        help="Explicit provider override (shlex argv), highest precedence, applied to all roles",
    )
    probe_cmd = grader_sub.add_parser(
        "probe",
        help="Ask each role's provider one trivial question; report whether it answers and why not",
    )
    probe_cmd.add_argument(
        "--grader-profile",
        dest="grader_profile",
        default=None,
        help="Explicit provider override (shlex argv), highest precedence, applied to all roles",
    )
    probe_cmd.add_argument(
        "--timeout", type=int, default=None, help="Seconds to wait for an answer (default 45)"
    )


def dispatch(
    args: argparse.Namespace,
    *,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Dispatch ``ds grader profiles``."""
    from config.grader_profiles import describe_grader_selection

    if args.grader_command == "profiles":
        mapping = describe_grader_selection(cli_override=getattr(args, "grader_profile", None))
        return _print(
            {
                "ok": True,
                "grader_selection": mapping,
                "change_with": [
                    "--grader-profile (this command only)",
                    "DS_GRADER_PROFILE_<ROLE> (one role)",
                    "DS_GRADER_ARGV (all roles)",
                    "the config file named by DS_GRADER_PROFILE_CONFIG",
                ],
            }
        )

    if args.grader_command == "probe":
        return _probe(getattr(args, "grader_profile", None), getattr(args, "timeout", None))

    return _print({"ok": False, "error": f"unknown grader command: {args.grader_command}"})


def _probe(cli_override: str | None, timeout: int | None) -> int:
    """Probe each distinct provider once; exit 1 if any role's provider does not answer."""
    from config.grader_profiles import (
        GRADER_ROLES,
        UnresolvableGraderProfile,
        resolve_grader_profile,
    )
    from core.adapters.grader_runner import probe_grader

    outcomes: dict[str, dict] = {}  # type: ignore[type-arg]
    by_provider: dict[str, dict] = {}  # type: ignore[type-arg]
    for role in GRADER_ROLES:
        try:
            profile = resolve_grader_profile(role, cli_override=cli_override)
        except UnresolvableGraderProfile as exc:
            outcomes[role] = {"ok": False, "cause": "unresolved", "message": str(exc)}
            continue
        key = repr(sorted(profile.items(), key=lambda kv: kv[0]))
        if key not in by_provider:
            by_provider[key] = probe_grader(profile, timeout=timeout)
        outcomes[role] = by_provider[key]
    ok = all(o["ok"] for o in outcomes.values())
    _print({"ok": ok, "probe": outcomes})
    return 0 if ok else 1
