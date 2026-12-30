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
from the code. The test refuses, so a figure cannot rot again:

* a ``<!--`` fragment that is a ``cc`` marker only in intent (``<!--cc:leaves-->``, a close tag
  with no open, ``<!-- cc:leaves -->`` never closed): a typo makes the figure inside it invisible
  to ``--write``, so it is a failure, not a comment;
* a figure typed outside a marker, whatever its wording. Guarded: a number followed within two
  words by a guarded noun (group, leaf, command, routable, routed, unrouted), or joined to it by a
  hyphen (``150-leaf commands``), with emphasis and code marks ignored (``150 **leaf** commands``);
  a guarded noun, with an optional ``total``, followed by ``:``, ``=``, ``|`` or a spaced dash and a
  number (``Leaf commands: 150``, ``| Leaf commands | 150 |``, ``Leaf commands - 150``,
  ``Leaf commands total: 150``), or by a number in parentheses (``leaf commands (150)``, also
  ``( 150 )``); ``150+`` or ``150 +`` before the noun; ``the number (or count, or total) of leaf
  commands is (are, was, were) 150``, with up to two words before the noun; and any number in the prose of a
  paragraph that carries a marker, with or without a closing full stop. In a paragraph with no
  marker a number that follows a label word (``exit 78``, ``step 3``, ``version 2``, ``PR 1118``,
  ``#1118``) names an exit code, a step or an issue, not a count, and is skipped; a count after it
  in the same sentence (``Phase 2 routes 78 commands``) is still read. In a paragraph that carries a
  marker no label exempts a number.
  Not guarded, by design: what is in parentheses or in code spans of a paragraph that carries a
  marker (explanation: ``exit 78`` there is legal); a number spelled out in words, which is how a
  different fact about the same nouns (the thirty leaf commands one crate answers) is written
  down; more than two words between the number and the noun; a bare number with no counted noun
  (``78/156``, ``Exactly 78 of them route``) in a paragraph with no marker, because the documents
  state other facts that way (``16 of them against golden fixtures``, ``the 401/400/202 answers``)
  and no rule can tell them apart; a number in one table cell and its noun in another cell other
  than the one before it. In a paragraph that carries a marker a number outside parentheses is read
  whatever follows it.
  Refused though harmless, by design (no rule tells them from a restated figure, and a refusal is
  the safe side: write the sentence another way or put the number in parentheses): a counted
  noun, a spaced dash and a number that counts something else (``Commands - 2 per line are
  shown.``, ``Leaf - 3 levels deep node.``); a number that counts something else directly before
  a counted noun (``Order of 4 groups matter?``); and a label of the counted noun with a number
  (``Unrouted: 0 left.``, which is also a real restated figure). More than two words between
  ``number of`` and the noun are not read either.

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

#: A figure's value never contains a tag, so an open tag whose close is mistyped cannot reach out to
#: the next marker's close tag and swallow what lies between.
_INLINE = re.compile(r"<!-- cc:(?P<key>[a-z_]+) -->(?P<value>[^<]*)<!-- /cc -->")
_TABLE = re.compile(
    r"(?P<head><!-- cc-table:begin[^\n]*-->\n)(?P<body>.*?)(?P<tail><!-- cc-table:end -->)",
    re.DOTALL,
)
#: A malformed marker: a ``<!--`` that opens like a ``cc`` marker (or the ``cc-table`` lines) and is
#: left once every well-formed marker and table has been taken out of the text.
_MARKER_FRAGMENT = re.compile(r"<!--\s*/?\s*cc(?![A-Za-z0-9_])[^>\n]*>?", re.IGNORECASE)
_COUNTED_NOUN = r"(?:groups?|leaf|leaves|commands?|routable|routed|unrouted)"
#: Emphasis and code marks, which may sit between a number and its noun (``150 **leaf** commands``).
_MARKUP = re.compile(r"[*`~]+|(?<![A-Za-z0-9])_+|_+(?![A-Za-z0-9])")
#: Where a number stops being a number: not before a word character, hyphen or a decimal part, so a
#: full stop that ends the sentence does not hide it.
_NUMBER_END = r"(?![\w-]|\.\w)"
_NUMBER_START = r"(?<![\w.#-])\d+"
#: A figure this module owns stated in prose outside a marker, in any wording: a number followed
#: within two words by a noun it counts (or hyphenated to it, or followed by ``+``), a noun (with an
#: optional ``total``) followed by ``:``, ``=``, ``|`` or a spaced dash and a number or a number in
#: parentheses, and "the number of ... is N".
_UNIT_FIGURE = re.compile(
    rf"{_NUMBER_START}(?:\s*\+)?(?:-|(?:\s+[\w-]+){{0,2}}?\s+){_COUNTED_NOUN}\b"
    rf"|\b{_COUNTED_NOUN}\b(?:\s+total)?(?:\s*[:=|]|\s+-)\s*\d+{_NUMBER_END}"
    rf"|\b{_COUNTED_NOUN}\b\s*\(\s*\d+\s*\)"
    rf"|\b(?:number|count|total)\s+of\s+(?:[\w-]+\s+){{0,2}}?{_COUNTED_NOUN}\b"
    rf"\s+(?:is|are|was|were)\s+\d+{_NUMBER_END}",
    re.IGNORECASE,
)
#: A word that makes the number after it a label (an exit code, a step, an issue), not a count.
_LABEL_BEFORE = re.compile(
    r"\b(?:exit|step|version|phase|pr|issue|line|section|chapter|number|no|code|status|rule|gate"
    r"|wave|stage|part|tier|level|release|v)\W{0,2}$",
    re.IGNORECASE,
)
_PROSE_NUMBER = re.compile(rf"{_NUMBER_START}{_NUMBER_END}(?:\s+[\w-]+){{0,2}}")
_CODE_SPAN = re.compile(r"`[^`\n]*`")
_PARENTHESIS = re.compile(r"\([^()]*\)")
_ELIDED = "\x00"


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


def _without_markers(text: str) -> str:
    """``text`` with the generated table taken out and each well-formed marker replaced by a hole."""
    return _INLINE.sub(_ELIDED, _TABLE.sub("", text))


def malformed_markers(text: str) -> list[str]:
    """Every ``<!--`` fragment that reads as a ``cc`` marker and is not a well-formed one."""
    return [m.group(0).strip() for m in _MARKER_FRAGMENT.finditer(_without_markers(text))]


def bare_figures(text: str) -> list[str]:
    """Every figure the text states outside a marker, in any wording (see the module docstring)."""
    rest = _without_markers(text)
    unit = _MARKUP.sub("", rest)
    found = []
    at = 0
    while m := _UNIT_FIGURE.search(unit, at):
        at = m.end()
        if m.group(0)[0].isdigit() and _LABEL_BEFORE.search(
            unit[max(0, m.start() - 12) : m.start()]
        ):
            # `Phase 2 routes 78 commands`: the 2 is a label, but the match that began at it has
            # swallowed the real count; look again from the next character.
            at = m.start() + 1
            continue
        found.append(m.group(0))
    for paragraph in re.split(r"\n\s*\n", rest):
        if _ELIDED not in paragraph:
            continue
        prose = _CODE_SPAN.sub("", paragraph)
        while (inner := _PARENTHESIS.sub("", prose)) != prose:
            prose = inner
        found += [m.group(0) for m in _PROSE_NUMBER.finditer(prose)]
    return list(dict.fromkeys(" ".join(f.split()) for f in found))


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
        found += [f"{name}: malformed count marker {s!r}" for s in malformed_markers(text)]
        found += [f"{name}: a count stated outside a marker: {s!r}" for s in bare_figures(text)]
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
