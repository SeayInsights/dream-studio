"""One reported turn of model usage, for any provider.

A turn that did not report counts is not a row. A model with no published rate
stores ``cost_usd`` as null and ``cost_status`` as ``unpriced``. A missing rate
is not ``$0``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from canonical.events.envelope import CanonicalEventEnvelope
from canonical.events.types import EventType
from core.pricing.claude_models import UnknownModelPricing, compute_cost
from emitters.shared.spool_writer import write_envelopes

_PROVIDER_MAX = 64
_MODEL_MAX = 256
_SESSION_MAX = 128
_TOKEN_MAX = 80


class UsageRejected(ValueError):
    """The report is not a turn that reported counts."""


@dataclass(frozen=True)
class TurnCounts:
    input_tokens: int
    output_tokens: int
    cache_creation_tokens: int
    cache_read_tokens: int

    def reported(self) -> bool:
        return any(
            value > 0
            for value in (
                self.input_tokens,
                self.output_tokens,
                self.cache_creation_tokens,
                self.cache_read_tokens,
            )
        )


@dataclass(frozen=True)
class UsageQuote:
    cost_usd: float | None
    cost_status: str


def quote_cost(model: str, counts: TurnCounts) -> UsageQuote:
    """Price ``model`` from the published table. No rate means unpriced, not zero."""
    if not model or model in {"unspecified", "unknown"}:
        return UsageQuote(None, "unpriced")
    try:
        cost = compute_cost(
            model,
            counts.input_tokens,
            counts.output_tokens,
            counts.cache_creation_tokens,
            counts.cache_read_tokens,
            strict=True,
        )
    except UnknownModelPricing:
        return UsageQuote(None, "unpriced")
    return UsageQuote(round(cost, 6), "priced")


def _plain(value: str, limit: int, label: str) -> str:
    text = value.strip()
    if not text or len(text) > limit or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise UsageRejected(f"{label} must be 1 to {limit} characters with no control characters")
    return text


def _count(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise UsageRejected(f"{label} must be a non-negative integer")
    return value


def record_session_usage(
    *,
    provider: str,
    model: str,
    session_id: str,
    report_token: str,
    input_tokens: int,
    output_tokens: int,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
    project_id: str | None = None,
) -> dict[str, Any]:
    """Write one ``token.consumed`` row and ingest it. Returns the stored summary.

    ``report_token`` is the event id, so a retry of the same report does not
    add a second row.
    """
    provider = _plain(provider, _PROVIDER_MAX, "provider")
    model = _plain(model, _MODEL_MAX, "model")
    session_id = _plain(session_id, _SESSION_MAX, "session")
    report_token = _plain(report_token, _TOKEN_MAX, "report token")
    if project_id is not None:
        project_id = _plain(project_id, _SESSION_MAX, "project")
    counts = TurnCounts(
        _count(input_tokens, "input tokens"),
        _count(output_tokens, "output tokens"),
        _count(cache_creation_tokens, "cache write tokens"),
        _count(cache_read_tokens, "cache read tokens"),
    )
    if not counts.reported():
        raise UsageRejected("a turn that reported no tokens is not recorded")

    quote = quote_cost(model, counts)
    payload: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "input_tokens": counts.input_tokens,
        "output_tokens": counts.output_tokens,
        "cache_creation_input_tokens": counts.cache_creation_tokens,
        "cache_read_input_tokens": counts.cache_read_tokens,
        "granularity": "session_turn",
        "cost_usd": quote.cost_usd,
        "cost_status": quote.cost_status,
        "report_token": report_token,
    }
    trace: dict[str, Any] = {
        "provider": provider,
        "model_id": model,
        "session_id": session_id,
        "attribution_status": "partial" if project_id else "orphan",
    }
    if project_id:
        trace["project_id"] = project_id
    envelope = CanonicalEventEnvelope(
        event_id=report_token,
        event_type=EventType.TOKEN_CONSUMED.value,
        session_id=session_id,
        payload=payload,
        project_id=project_id,
        trace=trace,
    )
    write_envelopes([envelope])
    from spool.ingestor import ingest_pending

    ingest_pending()
    return {
        "event_id": report_token,
        "provider": provider,
        "model": model,
        "session_id": session_id,
        "project_id": project_id,
        "input_tokens": counts.input_tokens,
        "output_tokens": counts.output_tokens,
        "cost_usd": quote.cost_usd,
        "cost_status": quote.cost_status,
    }
