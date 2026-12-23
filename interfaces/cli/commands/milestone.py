"""ds milestone command group — milestone lifecycle management."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Parser registration
# ---------------------------------------------------------------------------


def register(subcommands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Attach the ``milestone`` subparser tree to *subcommands*."""
    milestone_cmd = subcommands.add_parser("milestone", help="Manage project milestones")
    ms_sub = milestone_cmd.add_subparsers(dest="milestone_command", required=True)

    ms_close = ms_sub.add_parser("close", help="Close a milestone (runs verification sequence)")
    ms_close.add_argument("milestone_id", help="Milestone UUID")
    ms_close.add_argument(
        "--force", action="store_true", default=False, help="Bypass gate failures"
    )
    ms_close.add_argument("--planning-root", default=None, help="Override .planning/ directory")
    ms_close.add_argument(
        "--message",
        dest="operator_message",
        default=None,
        help=(
            "Close in the operator's own words, without the gate artifacts. "
            "The message is the operator speaking. An agent must not supply it. "
            "Open work orders stay as they are. Does not combine with --force."
        ),
    )

    ms_delete = ms_sub.add_parser(
        "delete",
        help="Delete a milestone and the work orders under it",
    )
    ms_delete.add_argument("milestone_id", help="Milestone UUID")
    ms_delete.add_argument(
        "--reason",
        required=True,
        help=(
            "Why this milestone should not be here. The reason is the operator speaking. "
            "An agent must not supply it."
        ),
    )

    ms_create = ms_sub.add_parser(
        "create",
        help="Create a milestone (the single authoring door; adapters must not write SQL)",
    )
    ms_create.add_argument("project_id", help="Project UUID")
    ms_create.add_argument("--title", required=True, help="Milestone title")
    ms_create.add_argument(
        "--description",
        required=True,
        help=(
            "The PROMPT the work orders under this milestone answer to: what it is"
            " for and what it delivers. Required, because a milestone with only a"
            " title gives every work order beneath it nothing to derive its own goal"
            " from."
        ),
    )
    ms_create.add_argument(
        "--order", type=int, default=0, dest="order_index", help="Sequence hint (advisory)"
    )

    ms_list = ms_sub.add_parser("list", help="List milestones for a project")
    ms_list.add_argument("project_id", help="Project UUID")

    ms_status = ms_sub.add_parser("status", help="Show milestone detail and open gate checks")
    ms_status.add_argument("milestone_id", help="Milestone UUID")
    ms_status.add_argument("--planning-root", default=None, help="Override .planning/ directory")


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def dispatch(
    args: argparse.Namespace,
    *,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    if args.milestone_command == "close":
        if args.operator_message is not None:
            return _milestone_close_on_message(
                milestone_id=args.milestone_id,
                operator_message=args.operator_message,
                force=args.force,
                source_root=source_root,
                dream_studio_home=dream_studio_home,
            )
        return _milestone_close(
            milestone_id=args.milestone_id,
            force=args.force,
            planning_root=Path(args.planning_root) if args.planning_root else None,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.milestone_command == "delete":
        return _milestone_delete(
            milestone_id=args.milestone_id,
            reason=args.reason,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.milestone_command == "create":
        return _milestone_create(
            project_id=args.project_id,
            title=args.title,
            description=args.description,
            order_index=args.order_index,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.milestone_command == "list":
        return _milestone_list(
            project_id=args.project_id,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    if args.milestone_command == "status":
        return _milestone_status(
            milestone_id=args.milestone_id,
            planning_root=Path(args.planning_root) if args.planning_root else None,
            source_root=source_root,
            dream_studio_home=dream_studio_home,
        )
    print(f"Unknown milestone command: {args.milestone_command}", file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------
# Implementations
# ---------------------------------------------------------------------------


def _milestone_close_on_message(
    *,
    milestone_id: str,
    operator_message: str,
    force: bool,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    if force:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "An operator message does not combine with --force.",
                }
            )
        )
        return 1
    from core.milestones.operator import close_on_operator_message

    result = close_on_operator_message(
        milestone_id=milestone_id,
        operator_message=operator_message,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result))
    return 0 if result.get("ok") else 1


def _milestone_delete(
    *,
    milestone_id: str,
    reason: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    from core.milestones.operator import delete_milestone

    result = delete_milestone(
        milestone_id=milestone_id,
        reason=reason,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result))
    return 0 if result.get("ok") else 1


def _milestone_close(
    *,
    milestone_id: str,
    force: bool = False,
    planning_root: Path | None = None,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """CLI wrapper around ``core.milestones.close.close_milestone``.

    The pure function returns one canonical result dict; this wrapper
    formats the legacy operator-facing output:
    - failures (missing milestone / open WOs / gate failures) → JSON to
      stdout + exit 1;
    - forced bypass with failures → emit
      ``[gate.bypassed] WARNING: <reason>`` to stderr per failure, then
      the success line;
    - success → plain-text ``Milestone <id> closed. Run ds project
      status <project_id> to see updated progress.``
    """

    from core.milestones.close import close_milestone

    result = close_milestone(
        milestone_id=milestone_id,
        force=force,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
        planning_root=planning_root,
    )

    if not result.get("ok"):
        print(json.dumps(result))
        return 1

    if result.get("forced") and result.get("bypassed_gates"):
        for reason in result["bypassed_gates"]:
            print(f"[gate.bypassed] WARNING: {reason}", file=sys.stderr)

    print(
        f"Milestone {milestone_id} closed."
        f" Run ds project status {result['project_id']} to see updated progress."
    )
    return 0


def _milestone_list(
    *,
    project_id: str,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    from core.milestones.queries import list_milestones

    result = list_milestones(
        project_id=project_id,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _milestone_status(
    *,
    milestone_id: str,
    planning_root: Path | None = None,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    from core.milestones.queries import get_milestone_status

    result = get_milestone_status(
        milestone_id=milestone_id,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
        planning_root=planning_root,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


def _milestone_create(
    *,
    project_id: str,
    title: str,
    description: str,
    order_index: int,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Create a milestone through the authority, not by hand.

    WO-WO-LIFECYCLE-SURFACE task 1. Every authoring action was previously raw SQL by an
    adapter. That is a rule violation on its own, and it is also why no structural
    invariant could be enforced: there was no single place to enforce one.
    """
    from core.milestones.mutations import create_milestone

    result = create_milestone(
        project_id=project_id,
        title=title,
        description=description,
        order_index=order_index,
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    print(json.dumps(result, indent=2))
    if not result.get("ok"):
        return 1

    milestone_id = result.get("milestone_id", "")
    print(
        f"\nMilestone created: {milestone_id[:8]}"
        f"\nA milestone should carry MORE THAN ONE work order. Add them with:"
        f"\n  ds work-order create {project_id} --milestone {milestone_id} --title ..."
    )
    return 0
