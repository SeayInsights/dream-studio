"""The id of a run the harness launched, and how a child's id carries its lineage.

The harness sets ``DS_RUN_ID`` in the environment of every run it launches, and every authority
write made inside that run stamps it (``core.work_orders.run_identity``). A run launched from
inside another run gets ``<parent>/<suffix>``; one launched from outside any run gets
``r-<suffix>``. Lineage in the id means "was this run launched by that one" is a prefix test
with no registry to keep in step.

Kept free of every other package so the provider adapters and the work-order engine can both
import it.
"""

from __future__ import annotations

import os
import uuid

#: Set by the harness in every run it launches.
RUN_ID_ENV = "DS_RUN_ID"
#: What a write made outside any launched run is attributed to.
UNKNOWN = "unknown"


def current_run() -> str:
    """The run this process is part of, or ``unknown`` when the harness did not launch it."""
    return (os.environ.get(RUN_ID_ENV) or "").strip() or UNKNOWN


def new_run_id(suffix: str | None = None, parent: str | None = None) -> str:
    """A fresh run id: a child of ``parent`` (default: the current run) when that is known."""
    parent = current_run() if parent is None else parent
    suffix = suffix or uuid.uuid4().hex[:12]
    return f"{parent}/{suffix}" if parent and parent != UNKNOWN else f"r-{suffix}"


def is_same_or_descendant(runner: str, author: str) -> bool:
    """True when ``runner`` is ``author`` or was launched, directly or not, by it."""
    return runner == author or runner.startswith(author + "/")
