"""What a provider is told about the code at the start of a run, bounded, instead of finding it by searching.

A provider that is handed a task and no map spends its first turns listing and reading files. When the caller names
the symbols the task is about (``--context path.py::Class.method``), the harness asks the Rust index (``ds-rs context``)
for each one: the function's own source, the definitions of what it calls, the functions that call it, and the tests
among those callers. That is rendered as one text block, cut to a size cap, appended to the FIRST prompt only (a retry
prompt carries the failure delta, not the context again), and recorded in the evidence as a ``note`` with the text and
what was left out.

IT IS OPTIONAL AND SAYS SO. ``ds-rs`` is an optional binary (see ``native``). With no target, nothing happens. With
targets and no binary, or a target the index cannot resolve, the prompt is unchanged and the record says why; a run is
never refused on account of its context. The index matches calls by name, so the block says it can be wrong where two
functions share a name.

The indexed tree is the run's own clone at its base commit, read by a child process under a timeout. The cache file
lives under the studio home, outside the clone, so the provider cannot write to it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

from core.verified_runs import native
from core.verified_runs.contract import is_test_file

#: The packet is cut to this many characters in total, whatever the targets are.
MAX_PACKET_CHARS = 12_000
MAX_TARGETS = 8

_HEADER = (
    "Context from a code index of the repository at its base commit. Calls are matched by name, so it can be wrong "
    "where two functions share a name: read the file before relying on it."
)
_MIN_ROOM = 100  # below this a block is not worth starting: its own cut marker would not fit
_SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_.#]*")


class ContextTargetError(ValueError):
    """A ``path::symbol`` target that is not one. The message says how."""


@dataclass(frozen=True)
class ContextTarget:
    file: str  # relative to the repository, with ``/``
    symbol: str  # the qualified name, such as ``Class.method``

    def __str__(self) -> str:
        return f"{self.file}::{self.symbol}"


def parse_target(text: str) -> ContextTarget:
    """``path/to/file.py::Class.method`` as a target. A path outside the repository is refused here, not at the index."""
    file, sep, symbol = text.strip().rpartition("::")
    file = file.replace("\\", "/")
    if not sep or not file or not symbol:
        raise ContextTargetError(f"{text!r} is not path::symbol")
    parts = PurePosixPath(file).parts
    if file.startswith("/") or ".." in parts or (parts and ":" in parts[0]):
        raise ContextTargetError(f"{text!r} names a path outside the repository")
    if not _SYMBOL.fullmatch(symbol):
        raise ContextTargetError(f"{text!r} does not name a function")
    return ContextTarget(file, symbol)


@dataclass
class ContextPacket:
    """The block to append to the first prompt, and the account of how it was made."""

    text: str = ""
    #: One entry per target: {"target", "status": included|cut|unavailable, "chars", "reason"?}.
    targets: list[dict[str, Any]] = field(default_factory=list)
    cut: bool = False

    def evidence_payload(self) -> dict[str, Any]:
        return {
            "context_packet": {
                "chars": len(self.text),
                "cap": MAX_PACKET_CHARS,
                "cut": self.cut,
                "sha256": hashlib.sha256(self.text.encode("utf-8")).hexdigest(),
                "targets": self.targets,
                "text": self.text,
            }
        }


def _site(s: dict[str, Any]) -> str:
    return f"{s['path']}::{s['qualname']} (lines {s['start_line']}-{s['end_line']})"


def _render(packet: dict[str, Any]) -> str:
    target = packet["target"]
    lines = [f"### {_site(target)}", "```", packet.get("source", "").rstrip("\n"), "```"]
    if packet.get("source_lines_omitted"):
        lines.append(f"[{packet['source_lines_omitted']} more source lines not shown]")
    callees = packet.get("callees") or []
    if callees:
        lines.append("It calls:")
        for callee in callees:
            where = (
                "; ".join(_site(d) for d in callee.get("definitions", []))
                or "not defined in this repository"
            )
            more = callee.get("more_definitions") or 0
            lines.append(f"- {callee['name']}: {where}" + (f" (+{more} more)" if more else ""))
        if packet.get("callees_omitted"):
            lines.append(f"- [{packet['callees_omitted']} more callees not shown]")
    callers = packet.get("callers") or []
    tests = [c for c in callers if is_test_file(c["path"])]
    others = [c for c in callers if not is_test_file(c["path"])]
    if others:
        lines.append("Called by:")
        lines.extend(f"- {_site(c)}" for c in others)
    if tests:
        lines.append("Tests that reach it:")
        lines.extend(f"- {_site(c)}" for c in tests)
    if packet.get("callers_omitted"):
        lines.append(f"[{packet['callers_omitted']} more callers not shown]")
    return "\n".join(lines)


def cache_path(home: Path, repo: Path) -> Path:
    """One index cache per repository, kept under the studio home and outside every run's clone."""
    key = hashlib.sha256(str(Path(repo).resolve()).encode("utf-8", "replace")).hexdigest()[:16]
    return Path(home) / "cache" / f"repo-map-{key}.json"


def build_context(
    root: Path,
    targets: Sequence[ContextTarget],
    *,
    cache: Path | None = None,
    max_chars: int = MAX_PACKET_CHARS,
) -> ContextPacket | None:
    """The packet for ``targets`` read from ``root``, or None when there is nothing to say.

    None means no target was named. A packet with no text but with per-target reasons means targets were named and the
    index could not answer (no binary, an unknown symbol); the caller records it and leaves the prompt alone.
    """
    if not targets:
        return None
    packet = ContextPacket()
    if not native.available():
        packet.targets = [
            {"target": str(t), "status": "unavailable", "reason": "ds-rs was not found"}
            for t in targets
        ]
        return packet
    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    used = len(_HEADER) + 2
    for target in list(targets)[:MAX_TARGETS]:
        try:
            raw = native.context(root, target.file, target.symbol, cache)
            block = _render(raw)
        except (native.NativeError, KeyError, TypeError) as exc:
            packet.targets.append(
                {"target": str(target), "status": "unavailable", "reason": str(exc)[:300]}
            )
            continue
        room = max_chars - used - 2
        if room <= _MIN_ROOM:
            packet.targets.append({"target": str(target), "status": "cut", "chars": 0})
            packet.cut = True
            continue
        if len(block) > room:
            marker = "\n[cut to fit the size cap]"
            block = block[: max(room - len(marker), 0)] + marker
            packet.cut = True
            status = "cut"
        else:
            status = "included"
        blocks.append(block)
        used += len(block) + 2
        packet.targets.append({"target": str(target), "status": status, "chars": len(block)})
    for target in list(targets)[MAX_TARGETS:]:
        packet.targets.append({"target": str(target), "status": "cut", "chars": 0})
        packet.cut = True
    if blocks:
        packet.text = "\n\n".join([_HEADER, *blocks])
    return packet
