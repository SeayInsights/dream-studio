"""Per-turn run telemetry, derived from the provider's raw stream-json lines and stored in the run's evidence record.

The adapter already keeps the raw lines (hashed in the record as ``event_log``) and the final ``result`` totals. What
neither shows is the run's shape over time: how many model turns it took, what each turn cost, which tools each turn
called and whether the call failed, and how often the CLI retried the API before a turn arrived. ``normalize_claude_stream``
turns the raw lines into that, as a pure function of the lines and nothing else.

DERIVED, NOT TRUSTED. The telemetry is computed from the same bytes the record hashes, so ``verify_telemetry`` can
recompute it from the raw log and compare: a telemetry entry that does not match its log is reported, and the evidence
gate fails on it. A figure the provider did not report is None, never zero (the same rule ``Usage`` follows).

SHAPE, from the CLI's stream-json output: one ``assistant`` line per content block, every line of one model message
sharing ``message.id`` and carrying that message's ``model``, ``usage`` and ``stop_reason``; ``user`` lines carry the
``tool_result`` blocks; ``system`` lines with ``subtype`` ``api_retry`` (``attempt``, ``max_retries``,
``retry_delay_ms``, ``error_status``, ``error``) are the CLI retrying a failed API request. A retry is recorded against
the turn that follows it (``before_turn``), because that is the turn it delayed. A message with no id is its own turn.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from core.verified_runs.evidence import EvidenceStore, RunRecord

SCHEMA = 1
_USAGE_KEYS = (
    ("input_tokens", "input_tokens"),
    ("output_tokens", "output_tokens"),
    ("cache_read_input_tokens", "cache_read_tokens"),
    ("cache_creation_input_tokens", "cache_creation_tokens"),
)
_TEXT_LIMIT = 200


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _usage(raw: Any) -> dict[str, int | None]:
    raw = raw if isinstance(raw, dict) else {}
    return {name: _count(raw.get(key)) for key, name in _USAGE_KEYS}


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value if len(value) <= _TEXT_LIMIT else value[:_TEXT_LIMIT] + f"...[{len(value)} chars]"


def _sum(turns: list[dict[str, Any]], name: str) -> int | None:
    figures = [t["usage"][name] for t in turns if t["usage"][name] is not None]
    return sum(figures) if figures else None


def normalize_claude_stream(raw_lines: Iterable[str]) -> dict[str, Any]:
    """The telemetry payload for one attempt's raw stream-json lines. Pure: the same lines give the same payload."""
    turns: list[dict[str, Any]] = []
    by_message: dict[str, dict[str, Any]] = {}
    calls: dict[str, dict[str, Any]] = {}
    retries: list[dict[str, Any]] = []
    unreadable = 0
    orphan_results = 0

    for index, line in enumerate(raw_lines):
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            obj = None
        if not isinstance(obj, dict):
            unreadable += 1
            continue
        kind = obj.get("type")
        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}

        if kind == "system" and obj.get("subtype") == "api_retry":
            retries.append(
                {
                    "before_turn": len(turns),
                    "attempt": _count(obj.get("attempt")),
                    "max_retries": _count(obj.get("max_retries")),
                    "delay_ms": _count(obj.get("retry_delay_ms")),
                    "status": _count(obj.get("error_status")),
                    "error": _text(obj.get("error")),
                    "line": index,
                }
            )
        elif kind == "assistant":
            message_id = message.get("id")
            turn = by_message.get(message_id) if isinstance(message_id, str) else None
            if turn is None:
                turn = {
                    "turn": len(turns),
                    "message_id": message_id if isinstance(message_id, str) else None,
                    "line": index,
                    "model": None,
                    "stop_reason": None,
                    "usage": _usage(None),
                    "tool_calls": [],
                }
                turns.append(turn)
                if isinstance(message_id, str):
                    by_message[message_id] = turn
            if isinstance(message.get("model"), str):
                turn["model"] = message["model"]
            if isinstance(message.get("stop_reason"), str):
                turn["stop_reason"] = message["stop_reason"]
            if isinstance(message.get("usage"), dict):
                turn["usage"] = _usage(
                    message["usage"]
                )  # the last line of a message carries its final figures
            content = message.get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    call = {
                        "id": block.get("id") if isinstance(block.get("id"), str) else None,
                        "name": block.get("name") if isinstance(block.get("name"), str) else None,
                        "is_error": None,  # None: no result seen
                    }
                    turn["tool_calls"].append(call)
                    if call["id"] is not None:
                        calls[call["id"]] = call
        elif kind == "user":
            content = message.get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    call = calls.get(block.get("tool_use_id"))
                    if call is None:
                        orphan_results += 1
                    else:
                        call["is_error"] = bool(block.get("is_error"))

    all_calls = [c for t in turns for c in t["tool_calls"]]
    return {
        "schema": SCHEMA,
        "provider": "claude_code",
        "turns": turns,
        "retries": retries,
        "totals": {
            "turns": len(turns),
            "tool_calls": len(all_calls),
            "tool_errors": sum(1 for c in all_calls if c["is_error"] is True),
            "tool_calls_without_result": sum(1 for c in all_calls if c["is_error"] is None),
            "retries": len(retries),
            "orphan_tool_results": orphan_results,
            "unreadable_lines": unreadable,
            **{name: _sum(turns, name) for _, name in _USAGE_KEYS},
        },
    }


def record_telemetry(
    store: EvidenceStore, attempt: int, raw_lines: list[str], event_log: str
) -> dict[str, Any]:
    """Append the attempt's telemetry, naming the raw log it was derived from and that log's hash."""
    data = "".join(line.rstrip("\n") + "\n" for line in raw_lines).encode("utf-8")
    payload = normalize_claude_stream(raw_lines)
    payload["attempt"] = attempt
    payload["event_log"] = event_log
    payload["event_log_sha256"] = hashlib.sha256(data).hexdigest()
    return store.append("telemetry", payload)


def verify_telemetry(record: RunRecord) -> str | None:
    """None when every telemetry entry is what its raw event log yields; otherwise the reason it is not.

    A record with no telemetry entry (one written before telemetry existed) is not a failure; an entry whose log is
    gone, changed, or yields other figures is.
    """
    for entry in record.payloads("telemetry"):
        name = entry.get("event_log")
        if not isinstance(name, str):
            return "a telemetry entry names no raw event log"
        target = Path(record.path).with_name(name)
        if not target.exists():
            return f"the raw event log {name} behind a telemetry entry is missing"
        data = target.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry.get("event_log_sha256"):
            return f"the raw event log {name} is not the one the telemetry was derived from"
        derived = normalize_claude_stream(data.decode("utf-8", errors="replace").split("\n")[:-1])
        stored = {
            k: v for k, v in entry.items() if k not in ("attempt", "event_log", "event_log_sha256")
        }
        if derived != stored:
            return f"the telemetry for {name} does not match what the raw event log yields"
    return None
