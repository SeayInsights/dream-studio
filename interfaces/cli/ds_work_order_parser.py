"""File-backed Work Order CLI — argparse wiring and main() entrypoint.

Split from interfaces/cli/ds_work_order.py (WO-GF-CLI-split). ``build_parser()``
moves as one atomic unit (it wires the entire subparser tree and every
``set_defaults(func=cmd_X)``); ``main()`` stays alongside it since it is a
thin ``build_parser().parse_args() -> args.func(args)`` shell.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from core.work_orders import SUPPORTED_RENDER_TARGETS
from interfaces.cli.ds_work_order_core import (
    cmd_create,
    cmd_decide,
    cmd_decision_request,
    cmd_record_result,
    cmd_regenerate_handoff,
    cmd_render,
    cmd_report,
    cmd_request_decision,
    cmd_status,
    cmd_validate,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="File-backed Dream Studio Work Order utility")
    parser.add_argument(
        "--storage-root",
        help="Explicit Work Order storage root for tests or operator-selected local state.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create", help="Create a file-backed Work Order")
    create.add_argument("--from-file", required=True, help="Work Order JSON/YAML source")
    create.add_argument(
        "--allow-missing-target",
        action="store_true",
        help="Allow target_path to be missing during initial file-backed creation.",
    )
    create.set_defaults(func=cmd_create)

    validate = subparsers.add_parser("validate", help="Validate a stored Work Order")
    validate.add_argument("--id", required=True, help="Work Order ID")
    validate.set_defaults(func=cmd_validate)

    status = subparsers.add_parser("status", help="Read stored Work Order status")
    status.add_argument("--id", required=True, help="Work Order ID")
    status.set_defaults(func=cmd_status)

    render = subparsers.add_parser("render", help="Render a Work Order packet")
    render.add_argument("--id", required=True, help="Work Order ID")
    render.add_argument(
        "--target",
        required=True,
        choices=sorted(SUPPORTED_RENDER_TARGETS),
        help="Render target",
    )
    render.set_defaults(func=cmd_render)

    record_result = subparsers.add_parser("record-result", help="Record a file-backed Work Result")
    record_result.add_argument("--id", required=True, help="Work Order ID")
    record_result.add_argument("--from-file", required=True, help="Result markdown source")
    record_result.set_defaults(func=cmd_record_result)

    report = subparsers.add_parser("report", help="Generate a file-backed Work Order report")
    report.add_argument("--id", required=True, help="Work Order ID")
    report.set_defaults(func=cmd_report)

    regenerate_handoff = subparsers.add_parser(
        "regenerate-handoff",
        help="Regenerate a standalone Handoff Packet through the current generator",
    )
    regenerate_handoff.add_argument("--from-file", required=True, help="Existing Handoff Packet")
    regenerate_handoff.add_argument(
        "--to-file",
        required=True,
        help="Output path under Work Order storage or the sibling audit path",
    )
    regenerate_handoff.set_defaults(func=cmd_regenerate_handoff)

    decision_request = subparsers.add_parser(
        "decision-request", help="Show a pending or recorded operator decision"
    )
    decision_request.add_argument("--id", required=True, help="Work Order ID")
    decision_request.set_defaults(func=cmd_decision_request)

    request_decision = subparsers.add_parser(
        "request-decision", help="Create a file-backed operator decision request"
    )
    request_decision.add_argument("--id", required=True, help="Work Order ID")
    request_decision.add_argument("--phase-type", required=True, help="Decision phase type")
    request_decision.add_argument("--question", required=True, help="Question for the operator")
    request_decision.add_argument(
        "--recommended", required=True, help="Recommended decision from the phase taxonomy"
    )
    request_decision.set_defaults(func=cmd_request_decision)

    decide = subparsers.add_parser("decide", help="Record a file-backed operator decision")
    decide.add_argument("--id", required=True, help="Work Order ID")
    decide.add_argument("--decision", required=True, help="Selected operator decision")
    decide.add_argument("--reason", required=True, help="Operator decision reason")
    decide.add_argument("--decided-by", required=True, help="Decision actor, usually operator")
    decide.set_defaults(func=cmd_decide)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
