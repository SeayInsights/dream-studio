"""Spend accounting that keeps billed, measured and estimated amounts apart (work order d52d7474).

THREE KINDS, never added together.
  billed    - an amount an invoice or billing record says the account was charged. Nothing a provider CLI prints is this,
              so it is None unless a caller supplies a billing source.
  measured  - token counts the provider reported for a run. Counted, not priced.
  estimated - a dollar figure computed from tokens by someone's price list: the provider's own ``total_cost_usd`` when it
              says its basis is ``list`` (it is the CLI's list-price arithmetic, not a charge), or a figure Studio computed
              from a price table the caller supplied. Never presented as what was paid.

A figure the provider did not report is None, never zero. Totals say how many entries they cover, so a total over three
of five attempts is not read as a total over five.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from core.verified_runs.providers.base import Usage


@dataclass(frozen=True)
class SpendEntry:
    task_id: str
    attempt: int
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_creation_tokens: int | None
    estimated_usd: float | None
    estimate_basis: str | None  # "provider list price" | "studio price table" | None
    billed_usd: float | None = None

    @property
    def measured_tokens(self) -> int | None:
        """Input plus output plus cache tokens the provider reported, or None when input or output is missing.

        A sum over one side is not a measurement of the total, only a lower bound: reading it as the total lets a task
        whose output was never reported pass a token cap it may have exceeded. Cache counts are added when present.
        """
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return (
            self.input_tokens
            + self.output_tokens
            + (self.cache_read_tokens or 0)
            + (self.cache_creation_tokens or 0)
        )

    def as_payload(self) -> dict:
        return {
            "task_id": self.task_id,
            "attempt": self.attempt,
            "model": self.model,
            "measured": {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "cache_read_tokens": self.cache_read_tokens,
                "cache_creation_tokens": self.cache_creation_tokens,
            },
            "estimated": {"usd": self.estimated_usd, "basis": self.estimate_basis},
            "billed": {"usd": self.billed_usd},
        }


def entry_from_usage(
    task_id: str,
    attempt: int,
    usage: Usage,
    model: str | None = None,
    prices_per_million: dict[str, float] | None = None,
) -> SpendEntry:
    """Turn what a provider reported into a spend entry. ``prices_per_million`` is {"input": usd, "output": usd}."""
    estimated, basis = None, None
    if usage.reported_cost_usd is not None:
        estimated = usage.reported_cost_usd
        basis = (
            "provider list price"
            if usage.cost_basis == "list"
            else f"provider-reported ({usage.cost_basis or 'basis not stated'})"
        )
    elif prices_per_million and usage.input_tokens is not None and usage.output_tokens is not None:
        estimated = (
            usage.input_tokens * prices_per_million["input"]
            + usage.output_tokens * prices_per_million["output"]
        ) / 1_000_000
        basis = "studio price table (input and output tokens only)"
    return SpendEntry(
        task_id,
        attempt,
        model or (usage.models[0] if usage.models else None),
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_creation_tokens,
        estimated,
        basis,
    )


@dataclass(frozen=True)
class Totals:
    entries: int
    measured_tokens: int | None
    measured_entries: int
    estimated_usd: float | None
    estimated_entries: int
    billed_usd: float | None
    billed_entries: int

    def lines(self) -> list[str]:
        def part(label: str, value: object, covered: int) -> str:
            return f"{label}: {'unknown' if value is None else value} (known for {covered} of {self.entries})"

        return [
            part("measured tokens", self.measured_tokens, self.measured_entries),
            part(
                "estimated usd",
                None if self.estimated_usd is None else round(self.estimated_usd, 6),
                self.estimated_entries,
            ),
            part("billed usd", self.billed_usd, self.billed_entries),
        ]


def totals(entries: Iterable[SpendEntry]) -> Totals:
    items = list(entries)
    tokens = [e.measured_tokens for e in items if e.measured_tokens is not None]
    estimates = [e.estimated_usd for e in items if e.estimated_usd is not None]
    billed = [e.billed_usd for e in items if e.billed_usd is not None]
    return Totals(
        len(items),
        sum(tokens) if tokens else None,
        len(tokens),
        sum(estimates) if estimates else None,
        len(estimates),
        sum(billed) if billed else None,
        len(billed),
    )


@dataclass
class SpendLedger:
    entries: list[SpendEntry] = field(default_factory=list)

    def add(self, entry: SpendEntry) -> None:
        self.entries.append(entry)

    def for_task(self, task_id: str) -> Totals:
        return totals(e for e in self.entries if e.task_id == task_id)

    def aggregate(self) -> Totals:
        return totals(self.entries)

    def per_task(self) -> dict[str, Totals]:
        ids = dict.fromkeys(e.task_id for e in self.entries)
        return {task_id: self.for_task(task_id) for task_id in ids}
