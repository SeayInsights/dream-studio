"""``ds gate record`` — one turn's gate decisions, without the tool input."""

from __future__ import annotations

import argparse
import json
import sys

from core.telemetry.session_gate import GateRejected, decisions_from_text, record_session_gate


def add_gate_subcommand(subcommands: argparse._SubParsersAction) -> None:
    gate = subcommands.add_parser("gate", help="Record gate decisions a session made")
    commands = gate.add_subparsers(dest="gate_command", required=True)
    record = commands.add_parser("record", help="Record one turn's gate decisions")
    record.add_argument("--session", required=True, help="Session id")
    record.add_argument(
        "--report-token", required=True, help="Unique id of this report; a retry uses the same id"
    )
    record.add_argument(
        "--decisions",
        required=True,
        help="JSON list of tool, argument_shape, decision, and owner_confirmed",
    )
    record.add_argument(
        "--profile",
        default=None,
        help="Gate profile for the turn: reviewer, builder, research, or custom",
    )
    record.add_argument(
        "--project", default=None, help="Dream Studio project id, when the session has one"
    )
    record.set_defaults(func=cmd_gate_record)


def cmd_gate_record(args: argparse.Namespace) -> int:
    try:
        decisions = decisions_from_text(args.decisions)
        summary = record_session_gate(
            session_id=args.session,
            report_token=args.report_token,
            decisions=decisions,
            profile=args.profile,
            project_id=args.project,
        )
    except GateRejected as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(summary))
    return 0
