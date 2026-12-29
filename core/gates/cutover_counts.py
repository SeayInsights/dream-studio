"""The Rust cutover counts, computed from the code, and the documents that state them.

``rust/CUTOVER.md`` and ``rust/README.md`` quote how many command groups and leaf commands ``ds``
has and how many of them route to Rust. Those figures were typed by hand, compared with each other
(``tests/unit/test_rust_docs_agree.py``) and never with the code, so both documents went on saying
150 leaf commands after the command tree had 155. They are now computed here, from the argparse tree
(``interfaces.cli.ds.build_parser``) and the route tables of ``interfaces/cli/ds_route.py``, and the
documents carry the computed values inside markers this module rewrites.

Counting rules (the whole definition; nothing else is a count):

* A **group** is a top-level command of ``ds`` (``status``, ``work-order``...), whether or not it has
  subcommands. A **leaf command** is a parser with no subcommands: the thing an operator runs.
* An **alias** (two names registered for one parser) is one leaf, counted once under the name it was
  registered with first. A route entry may name either spelling.
* A **placeholder** word in a route entry (``<name>`` in ``projection status <name>``) is an operand,
  not a command word: the entry names the leaf ``projection status`` and counts once, however many
  values the operand takes.
* A leaf is **routed** when some entry of ``ROUTED``, ``ROUTED_WITH_ARGUMENTS`` or ``ROUTED_ARGS``
  (placeholders dropped) is the leaf's words or a leading part of them (an ``ROUTED_ARGS`` entry
  naming a group routes every leaf of it). A leaf matched by several entries counts once.
  ``routed_exact`` is the leaves matched by ``ROUTED``/``ROUTED_WITH_ARGUMENTS``; ``routed_prefix`` is
  the rest of the routed leaves, matched only by ``ROUTED_ARGS``.
* A route entry that names no leaf is **dangling** and is reported: a route to a command argparse no
  longer has is a defect, not a count.

A document states a figure inside ``<!-- cc:KEY -->VALUE<!-- /cc -->``; the per-group table sits
between ``<!-- cc-table:begin -->`` and ``<!-- cc-table:end -->`` lines. ``--write`` rewrites both
from the code. A figure typed outside a marker is refused by the test, so it cannot rot again.

Crates: every hyphenated ``ds-...`` name ``rust/README.md`` uses must be a workspace package or one of
its binaries (``ds-rs`` is the binary of ``ds-cli``), so a renamed or removed crate cannot stay in the
README; and every workspace package must be named there or declared unlisted on purpose in a
``<!-- crates-unlisted: ds-a, ds-b -->`` comment, so a new crate cannot go undocumented.

Usage::

    python -m core.gates.cutover_counts            # check the documents; exit 1 on a difference
    python -m core.gates.cutover_counts --write    # rewrite the markers from the code
    python -m core.gates.cutover_counts --print    # print the computed counts
"""

from __future__ import annotations

import argparse
import itertools
import re
import sys
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The documents that state the counts, and the keys each must state (at least once each).
DOCUMENTS: dict[str, tuple[str, ...]] = {
    "rust/CUTOVER.md": (
        "groups",
        "leaves",
        "routed",
        "routed_exact",
        "routed_prefix",
    ),
    "rust/README.md": ("groups", "leaves", "routed", "unrouted"),
}

_INLINE = re.compile(r"<!-- cc:(?P<key>[a-z_]+) -->(?P<value>.*?)<!-- /cc -->", re.DOTALL)
_TABLE = re.compile(
    r"(?P<head><!-- cc-table:begin[^\n]*-->\n)(?P<body>.*?)(?P<tail><!-- cc-table:end -->)",
    re.DOTALL,
)
#: A figure this module owns (a group total, the leaf total, the routed total) stated in prose
#: outside a marker. Other numbers about leaf commands (the 30 the `ds-doors` grammar answers) are
#: facts of their own and are not matched.
_BARE_FIGURE = re.compile(
    r"\b\d+\s+(?:command\s+)?groups?\b"
    r"|\b(?:and|of(?:\s+the)?)\s+\d+\s+leaf\s+commands?\b"
    r"|\b\d+\s+routable\s+commands?\b",
    re.IGNORECASE,
)


def _is_placeholder(word: str) -> bool:
    return word.startswith("<") and word.endswith(">")


def _spellings(path: list[list[str]]) -> list[tuple[str, ...]]:
    return [tuple(words) for words in itertools.product(*path)]


def leaf_commands(parser: argparse.ArgumentParser) -> list[list[tuple[str, ...]]]:
    """Every leaf of the tree, once, as the list of its spellings (the first is the canonical one).

    A subcommand name registered twice for one parser (an alias) yields one leaf with both names.
    """
    leaves: list[list[tuple[str, ...]]] = []

    def walk(node: argparse.ArgumentParser, names: list[list[str]]) -> None:
        sub = next(
            (a for a in node._actions if isinstance(a, argparse._SubParsersAction)),
            None,
        )
        if sub is None:
            leaves.append(_spellings(names))
            return
        by_parser: dict[int, tuple[argparse.ArgumentParser, list[str]]] = {}
        for name, child in sub.choices.items():
            by_parser.setdefault(id(child), (child, []))[1].append(name)
        for child, aliases in by_parser.values():
            walk(child, [*names, aliases])

    walk(parser, [])
    return leaves


def _route_tables() -> dict[str, frozenset[tuple[str, ...]]]:
    # ds_route imports nothing from Dream Studio; importing it never starts a process.
    from interfaces.cli import ds_route

    return {
        "ROUTED": ds_route.ROUTED,
        "ROUTED_WITH_ARGUMENTS": ds_route.ROUTED_WITH_ARGUMENTS,
        "ROUTED_ARGS": ds_route.ROUTED_ARGS,
    }


def _matches(entry: tuple[str, ...], spellings: list[tuple[str, ...]]) -> bool:
    words = tuple(w for w in entry if not _is_placeholder(w))
    return bool(words) and any(s[: len(words)] == words for s in spellings)


def compute() -> dict[str, Any]:
    """The counts: ``groups``, ``leaves``, ``routed``, ``unrouted``, ``routed_exact``,
    ``routed_prefix``, ``per_group`` ({group: (leaves, routed)}) and ``dangling``
    ([(table, entry)] naming no leaf)."""
    from interfaces.cli.ds import build_parser

    leaves = leaf_commands(build_parser())
    tables = _route_tables()
    exact = {*tables["ROUTED"], *tables["ROUTED_WITH_ARGUMENTS"]}
    prefix = set(tables["ROUTED_ARGS"])

    routed_exact: set[int] = set()
    routed_prefix: set[int] = set()
    for i, spellings in enumerate(leaves):
        if any(_matches(e, spellings) for e in exact):
            routed_exact.add(i)
        elif any(_matches(e, spellings) for e in prefix):
            routed_prefix.add(i)
    dangling = sorted(
        (table, " ".join(entry))
        for table, entries in tables.items()
        for entry in entries
        if not any(_matches(entry, spellings) for spellings in leaves)
    )

    total: Counter[str] = Counter()
    routed_in: Counter[str] = Counter()
    for i, spellings in enumerate(leaves):
        group = spellings[0][0]
        total[group] += 1
        routed_in[group] += i in routed_exact or i in routed_prefix
    routed = len(routed_exact) + len(routed_prefix)
    return {
        "groups": len(total),
        "leaves": len(leaves),
        "routed": routed,
        "unrouted": len(leaves) - routed,
        "routed_exact": len(routed_exact),
        "routed_prefix": len(routed_prefix),
        "per_group": {g: (total[g], routed_in[g]) for g in total},
        "dangling": dangling,
    }


def render_table(counts: dict[str, Any]) -> str:
    rows = ["| Group | Leaf commands | Routed to Rust | Python only |", "|---|---:|---:|---:|"]
    for group, (leaves, routed) in sorted(counts["per_group"].items()):
        rows.append(f"| `{group}` | {leaves} | {routed} | {leaves - routed} |")
    rows.append(
        f"| **all {counts['groups']} groups** | **{counts['leaves']}** | **{counts['routed']}** "
        f"| **{counts['unrouted']}** |"
    )
    return "\n".join(rows) + "\n"


def render(text: str, counts: dict[str, Any]) -> str:
    """``text`` with every marker's value replaced by the computed one."""

    def inline(m: re.Match[str]) -> str:
        key = m.group("key")
        if key not in counts or isinstance(counts[key], (dict, list)):
            raise KeyError(f"unknown count key {key!r}")
        return f"<!-- cc:{key} -->{counts[key]}<!-- /cc -->"

    text = _INLINE.sub(inline, text)
    return _TABLE.sub(
        lambda m: m.group("head") + "\n" + render_table(counts) + "\n" + m.group("tail"), text
    )


_CRATE_NAME = re.compile(r"(?<![\w/.-])ds-[a-z0-9]+(?:-[a-z0-9]+)*")
_UNLISTED = re.compile(r"<!-- crates-unlisted:(?P<names>[^>]*?)-->")


def crate_problems(readme: str, crates: dict[str, set[str]]) -> list[str]:
    """Every way ``readme`` and the workspace (``workspace_crates``) disagree about crate names."""
    known = set(crates).union(*crates.values())
    unlisted = {n.strip() for m in _UNLISTED.finditer(readme) for n in m.group("names").split(",")}
    unlisted.discard("")
    named = set(_CRATE_NAME.findall(_UNLISTED.sub("", readme)))
    found = [
        f"README names `{n}`, which is no workspace crate or binary" for n in sorted(named - known)
    ]
    found += [
        f"README declares `{n}` unlisted, which is no workspace crate"
        for n in sorted(unlisted - set(crates))
    ]
    found += [f"README declares `{n}` unlisted and also names it" for n in sorted(unlisted & named)]
    for name, bins in sorted(crates.items()):
        if name not in named | unlisted and not bins & named:
            found.append(
                f"workspace crate `{name}` is not named in the README or declared unlisted"
            )
    return found


def problems(repo_root: Path = REPO_ROOT, counts: dict[str, Any] | None = None) -> list[str]:
    """Every way the documents disagree with the code; empty when they agree."""
    counts = counts if counts is not None else compute()
    found = [
        f"{table} entry {entry!r} names no `ds` command" for table, entry in counts["dangling"]
    ]
    for name, required in DOCUMENTS.items():
        text = (repo_root / name).read_text(encoding="utf-8")
        stated = {m.group("key") for m in _INLINE.finditer(text)}
        found += [f"{name}: no <!-- cc:{key} --> marker" for key in required if key not in stated]
        try:
            fresh = render(text, counts)
        except KeyError as exc:
            found.append(f"{name}: {exc.args[0]}")
            continue
        if fresh != text:
            found.append(f"{name}: stated counts differ from the code (run --write)")
        if name == "rust/README.md":
            found += crate_problems(text, workspace_crates(repo_root / "rust"))
        outside = _BARE_FIGURE.findall(_INLINE.sub("N", _TABLE.sub("", text)))
        found += [f"{name}: a count stated outside a marker: {s!r}" for s in outside]
    return found


def write(repo_root: Path = REPO_ROOT) -> list[str]:
    """Rewrite every marker from the code; the files touched."""
    counts = compute()
    touched = []
    for name in DOCUMENTS:
        path = repo_root / name
        raw = path.read_bytes()
        eol = "\r\n" if b"\r\n" in raw else "\n"
        text = raw.decode("utf-8").replace("\r\n", "\n")
        fresh = render(text, counts)
        if fresh != text:
            path.write_bytes(fresh.replace("\n", eol).encode("utf-8"))
            touched.append(name)
    return touched


def workspace_crates(rust_dir: Path) -> dict[str, set[str]]:
    """{package name: its binary names} for every member of the cargo workspace at ``rust_dir``."""
    members = tomllib.loads((rust_dir / "Cargo.toml").read_text(encoding="utf-8"))["workspace"][
        "members"
    ]
    crates: dict[str, set[str]] = {}
    for member in members:
        manifest = tomllib.loads((rust_dir / member / "Cargo.toml").read_text(encoding="utf-8"))
        crates[manifest["package"]["name"]] = {b["name"] for b in manifest.get("bin", [])}
    return crates


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="rewrite the documents' markers")
    mode.add_argument("--print", action="store_true", dest="show", help="print the counts")
    args = ap.parse_args(argv)
    sys.path.insert(0, str(REPO_ROOT))
    if args.show:
        counts = compute()
        print({k: v for k, v in counts.items() if k != "per_group"})
        print(render_table(counts))
        return 0
    if args.write:
        touched = write()
        print("rewrote: " + (", ".join(touched) if touched else "nothing (already current)"))
    found = problems()
    for line in found:
        print(line, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
