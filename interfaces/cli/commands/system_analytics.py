"""ds system command group — analytics-ingest/context-packet.

Split from interfaces/cli/commands/system.py (WO-GF-CLI-split). The facade at
interfaces/cli/commands/system.py re-exports this module's public+private
surface; interfaces/cli/commands/system_dispatch.py composes register_analytics()/
dispatch_analytics() together with the other three group siblings.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from interfaces.cli.cli_utils import _print, _with_conn

# ---------------------------------------------------------------------------
# Parser registration
# ---------------------------------------------------------------------------

#: Commands handled by this group.
ANALYTICS_COMMANDS = frozenset(
    {
        "analytics-ingest",
        "context-packet",
    }
)


def register_analytics(subcommands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Attach analytics-ingest/context-packet subparsers."""
    analytics_ingest = subcommands.add_parser(
        "analytics-ingest", help="Import normalized analytics facts into SQLite authority"
    )
    analytics_ingest.add_argument("--file", required=True, help="Normalized analytics JSON payload")
    analytics_ingest.add_argument(
        "--execute",
        action="store_true",
        default=False,
        help="Write records. Omit for dry-run planning.",
    )

    packet = subcommands.add_parser("context-packet", help="Preview a context packet")
    packet.add_argument("--adapter", default="codex")
    packet.add_argument("--packet-type", default="resume")
    packet.add_argument("--surface", dest="packet_type", help="Alias for --packet-type")
    packet.add_argument("--project-id", default="dream-studio")


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def dispatch_analytics(
    args: argparse.Namespace,
    *,
    source_root: Path,
    dream_studio_home: Path | None,
) -> int:
    """Route an analytics-ingest/context-packet command."""
    from core.analytics_ingestion import load_analytics_payload
    from core.shared_intelligence.context_packets import generate_shared_context_packet

    if args.command == "context-packet":
        return _with_conn(
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            callback=lambda conn: generate_shared_context_packet(
                conn,
                packet_id=f"dry-run-{args.adapter}-{args.packet_type}",
                adapter_id=args.adapter,
                packet_type=args.packet_type,
                project_id=args.project_id,
                persist=False,
            ),
        )

    if args.command == "analytics-ingest":
        payload = load_analytics_payload(args.file)
        return _analytics_ingest(
            source_root=source_root,
            dream_studio_home=dream_studio_home,
            payload=payload,
            execute=bool(args.execute),
        )

    return 1


# ---------------------------------------------------------------------------
# Implementation helpers
# ---------------------------------------------------------------------------


def _analytics_ingest(
    *,
    source_root: Path,
    dream_studio_home: Path | None,
    payload: dict[str, Any],
    execute: bool,
) -> int:
    from core.event_store.studio_db import _connect
    from interfaces.cli.ds import resolve_installed_runtime_paths

    paths = resolve_installed_runtime_paths(
        source_root=source_root,
        dream_studio_home=dream_studio_home,
    )
    if not paths.sqlite_path.exists():
        from core.config.sqlite_bootstrap import missing_authority_message

        raise RuntimeError(
            missing_authority_message(
                paths.sqlite_path,
                "Dream Studio SQLite authority is missing. Run rehearsal-install for a "
                "rehearsal home, or install/bootstrap the real runtime through an approved "
                "update plan.",
            )
        )
    from core.analytics_ingestion import ingest_analytics_payload

    with _connect(paths.sqlite_path) as conn:
        return _print(ingest_analytics_payload(conn, payload, execute=execute))
