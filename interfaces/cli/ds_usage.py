"""``ds usage record`` — one turn that reported its own token counts."""

from __future__ import annotations

import argparse
import json
import sys

from core.telemetry.session_usage import UsageRejected, record_session_usage


def add_usage_subcommand(subcommands: argparse._SubParsersAction) -> None:
    usage = subcommands.add_parser("usage", help="Record token counts a session reported")
    commands = usage.add_subparsers(dest="usage_command", required=True)
    record = commands.add_parser("record", help="Record one turn that reported token counts")
    record.add_argument(
        "--provider",
        required=True,
        help="Runtime that ran the turn, such as claude, codex, grok, or ollama",
    )
    record.add_argument(
        "--model",
        required=True,
        help="Model id the turn ran, or unspecified when the runtime did not name one",
    )
    record.add_argument("--session", required=True, help="Session id")
    record.add_argument(
        "--report-token", required=True, help="Unique id of this report; a retry uses the same id"
    )
    record.add_argument("--input", dest="input_tokens", type=int, required=True)
    record.add_argument("--output", dest="output_tokens", type=int, required=True)
    record.add_argument("--cache-write", dest="cache_write", type=int, default=0)
    record.add_argument("--cache-read", dest="cache_read", type=int, default=0)
    record.add_argument(
        "--project", default=None, help="Dream Studio project id, when the session has one"
    )
    record.set_defaults(func=cmd_usage_record)


def cmd_usage_record(args: argparse.Namespace) -> int:
    try:
        summary = record_session_usage(
            provider=args.provider,
            model=args.model,
            session_id=args.session,
            report_token=args.report_token,
            input_tokens=args.input_tokens,
            output_tokens=args.output_tokens,
            cache_creation_tokens=args.cache_write,
            cache_read_tokens=args.cache_read,
            project_id=args.project,
        )
    except UsageRejected as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(summary))
    return 0
