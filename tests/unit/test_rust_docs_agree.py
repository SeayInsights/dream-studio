"""rust/README.md and rust/CUTOVER.md state the same cutover counts.

CUTOVER.md owns the survey (how many command groups and leaf commands `ds` has, how many route
to Rust). README.md's "Next" section quotes those figures, and it was rewritten once because it
had drifted into describing work that was already done. The figures are the part a reader acts
on, so they are compared mechanically: a count changed in one document and not the other fails
here.
"""

from __future__ import annotations

import re
from pathlib import Path

_RUST = Path(__file__).resolve().parents[2] / "rust"


def _text(name: str) -> str:
    return " ".join((_RUST / name).read_text(encoding="utf-8").split())


def _only(pattern: str, text: str, what: str) -> tuple[str, ...]:
    """The groups of the one place `text` states `what`; the same figure stated twice must agree."""
    found = set(re.findall(pattern, text))
    assert found, f"{what}: no statement matches {pattern!r}"
    assert len(found) == 1, f"{what}: the document contradicts itself: {sorted(found)}"
    return found.pop()


def test_readme_counts_match_cutover_counts():
    cutover = _text("CUTOVER.md")
    readme = _text("README.md")
    next_section = readme.split("## Next", 1)[1]

    # CUTOVER states the totals twice (the survey and the counts); both must agree.
    groups, leaves = _only(
        r"(\d+) command groups and (\d+) leaf commands", cutover, "CUTOVER survey"
    )
    routable, leaves_again = _only(r"(\d+) routable commands of (\d+)", cutover, "CUTOVER counts")
    assert leaves == leaves_again, "CUTOVER's survey and its counts name different totals"

    stated_groups, stated_leaves = _only(
        r"(\d+) command groups and (\d+) leaf commands", next_section, "README Next"
    )
    stated_routed, stated_total, stated_rest = _only(
        r"(\d+) of the (\d+) leaf commands route to Rust today.*?so (\d+) do not",
        next_section,
        "README Next",
    )

    assert (stated_groups, stated_leaves) == (groups, leaves)
    assert (stated_routed, stated_total) == (routable, leaves)
    assert int(stated_rest) == int(leaves) - int(routable)
