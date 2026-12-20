"""Deterministic test sharding, so Full CI can run the suite on several runners at once.

``ci_gate.py --only test --shard I/N`` loads this as a pytest plugin (``-p``) and sets
``DREAM_STUDIO_TEST_SHARD=I/N``. Each shard then keeps the tests of the files assigned to it
and deselects the rest.

Two properties matter more than balance, because a test that belongs to no shard is a test that
never runs and nothing says so:

* Every test file maps to exactly one shard. :func:`shard_of` is a total function into
  ``range(count)``: a file the weighting did not see falls back to a stable hash, never to "none".
* The mapping is computed from the files on disk and nothing else. It does not depend on what a
  runner happened to collect, so six runners that collect slightly differently (a skipped import,
  a parametrization that varies) still agree on who owns which file.

Sharding is by whole file, so a file's tests keep their relative order and share a process, as
they do in a sequential run. Running shards on separate runners (not pytest-xdist workers in one
job) is deliberate: ``tests/conftest.py`` makes ONE session home and exports it in the
environment, and its ``install_markers_do_not_leak`` fixture cleans that home between tests.
xdist workers would inherit that environment and share the home concurrently.
"""

from __future__ import annotations

import os
import re
import zlib
from collections.abc import Mapping
from pathlib import Path

ENV_VAR = "DREAM_STUDIO_TEST_SHARD"

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SHARD_SPEC = re.compile(r"^(\d+)/(\d+)$")


def parse_shard(spec: str) -> tuple[int, int]:
    """Parse ``"I/N"`` (1-based) into ``(I, N)``; anything else is a usage error."""
    match = _SHARD_SPEC.match(spec.strip())
    if match is None:
        raise ValueError(f"shard must look like I/N (for example 2/6), got {spec!r}")
    index, count = int(match.group(1)), int(match.group(2))
    if not 1 <= index <= count:
        raise ValueError(f"shard index must be between 1 and {count}, got {index}/{count}")
    return index, count


def file_weights(root: Path = _REPO_ROOT) -> dict[str, int]:
    """Every test file under ``tests/`` (posix path relative to ``root``) with its size in bytes.

    Size stands in for run time: it is on disk, identical on every runner of one checkout, and
    needs no collection. It is a balance heuristic only; correctness never depends on it.
    """
    weights: dict[str, int] = {}
    for pattern in ("test_*.py", "*_test.py"):
        for path in (root / "tests").rglob(pattern):
            weights[path.relative_to(root).as_posix()] = path.stat().st_size
    return weights


def assign_shards(weights: Mapping[str, int], count: int) -> dict[str, int]:
    """Assign each file to a 0-based shard, heaviest first onto the lightest shard.

    Ties break on file path and then on shard number, so the result is a pure function of
    ``weights`` and ``count``.
    """
    if count < 1:
        raise ValueError(f"shard count must be at least 1, got {count}")
    loads = [0] * count
    assignment: dict[str, int] = {}
    for rel in sorted(weights, key=lambda name: (-weights[name], name)):
        target = min(range(count), key=lambda shard: (loads[shard], shard))
        assignment[rel] = target
        loads[target] += max(weights[rel], 1)
    return assignment


def shard_of(rel: str, assignment: Mapping[str, int], count: int) -> int:
    """The 0-based shard that owns ``rel``. Total: an unseen file hashes to a shard, never to none."""
    owned = assignment.get(rel)
    if owned is not None:
        return owned
    return zlib.crc32(rel.encode("utf-8")) % count


def pytest_collection_modifyitems(config, items):  # noqa: ANN001 - pytest hook signature
    spec = os.environ.get(ENV_VAR)
    if not spec:
        return
    try:
        index, count = parse_shard(spec)
    except ValueError as exc:
        import pytest

        raise pytest.UsageError(f"{ENV_VAR}: {exc}") from exc

    assignment = assign_shards(file_weights(), count)
    kept, dropped = [], []
    for item in items:
        rel = item.nodeid.split("::", 1)[0].replace("\\", "/")
        (kept if shard_of(rel, assignment, count) == index - 1 else dropped).append(item)

    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = kept
    config._shard_summary = (index, count, len(kept), len(kept) + len(dropped))


def pytest_terminal_summary(terminalreporter, config):  # noqa: ANN001 - pytest hook signature
    summary = getattr(config, "_shard_summary", None)
    if summary is not None:
        index, count, kept, collected = summary
        terminalreporter.write_line(
            f"[shard {index}/{count}] ran {kept} of {collected} collected tests"
        )
