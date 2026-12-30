"""rust/README.md and rust/CUTOVER.md state what the code says, not what each other says.

The two documents quoted the cutover counts (how many command groups and leaf commands `ds` has,
how many route to Rust) and this file compared them with each other. Both stayed at 150 leaf commands
while the argparse tree grew to 155, and a crate named in the README was checked by nothing. The
counts are now computed from the argparse tree and `interfaces/cli/ds_route.py`
(`core/gates/cutover_counts.py`, which also rewrites the figures in the documents), and the tests
here compare the documents with that, and the generator with an independent walk of the same code.
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

import pytest

from core.gates import cutover_counts as cc
from interfaces.cli import ds_route
from interfaces.cli.ds import build_parser

_REPO = Path(__file__).resolve().parents[2]


def _independent_leaves(parser: argparse.ArgumentParser, path=()):
    """Leaf paths by a deliberately different walk: through `_name_parser_map`, not `choices`.

    A name registered twice for one parser is one subcommand, so the names are grouped by the
    parser they point at and the first-registered one stands for it.
    """
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not subs:
        yield path
        return
    first_name = {}
    for name, child in subs[0]._name_parser_map.items():
        first_name.setdefault(id(child), (name, child))
    for name, child in first_name.values():
        yield from _independent_leaves(child, (*path, name))


def test_the_generated_counts_match_the_code():
    counts = cc.compute()
    leaves = list(_independent_leaves(build_parser()))
    assert counts["leaves"] == len(leaves) > 100, "the walk reached a stub, not the tree"
    assert counts["groups"] == len({p[0] for p in leaves})
    assert sum(n for n, _ in counts["per_group"].values()) == counts["leaves"]
    assert sum(r for _, r in counts["per_group"].values()) == counts["routed"]
    assert counts["routed"] + counts["unrouted"] == counts["leaves"]
    assert counts["routed_exact"] + counts["routed_prefix"] == counts["routed"]

    # Every route entry names a command argparse has, and no leaf is routed twice, so the
    # routed total is the size of the three tables (the placeholder of `projection status
    # <name>` is an operand: one entry, one leaf).
    assert counts["dangling"] == []
    assert counts["routed_exact"] == len(ds_route.ROUTED) + len(ds_route.ROUTED_WITH_ARGUMENTS)
    assert counts["routed_prefix"] == len(ds_route.ROUTED_ARGS)
    assert ("projection", "status", "<name>") in ds_route.ROUTED
    assert counts["per_group"]["projection"][1] == 2  # `list` and `status`, not one per name


def _subparsers(parser: argparse.ArgumentParser) -> argparse._SubParsersAction:
    return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))


def _add_alias(parser: argparse.ArgumentParser, words: tuple[str, ...], alias: str) -> None:
    """Register the parser at `words` under one more name, as `add_parser(..., aliases=[...])`."""
    for word in words[:-1]:
        parser = _subparsers(parser)._name_parser_map[word]
    names = _subparsers(parser)._name_parser_map
    names[alias] = names[words[-1]]


def _raw_leaf_names(parser: argparse.ArgumentParser) -> int:
    """The naive count the old walk made: every registered name of every subcommand."""
    if not [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]:
        return 1
    return sum(_raw_leaf_names(c) for c in _subparsers(parser)._name_parser_map.values())


def test_adding_an_alias_does_not_change_the_leaf_count(monkeypatch):
    plain = cc.compute()
    assert len(list(_independent_leaves(build_parser()))) == plain["leaves"]

    # An alias on a leaf (`aliases=["sh"]`) and one on a whole group are spellings, not commands:
    # the generator and the independent walk both still count each leaf once.
    def with_aliases():
        parser = build_parser()
        _add_alias(parser, ("work-order", "list"), "sh")
        _add_alias(parser, ("project",), "proj")
        return parser

    assert _raw_leaf_names(with_aliases()) > plain["leaves"], "the aliases were not registered"
    monkeypatch.setattr("interfaces.cli.ds.build_parser", with_aliases)
    counts = cc.compute()
    leaves = list(_independent_leaves(with_aliases()))
    assert counts["leaves"] == len(leaves) == plain["leaves"]
    assert counts["groups"] == len({p[0] for p in leaves}) == plain["groups"]
    assert counts["per_group"] == plain["per_group"]
    assert counts["routed"] == plain["routed"]


def test_the_counting_rules_on_a_tree_of_known_shape():
    root = argparse.ArgumentParser()
    top = root.add_subparsers(dest="c")
    top.add_parser("solo")
    grp = top.add_parser("grp").add_subparsers(dest="s")
    grp.add_parser("one", aliases=["uno"])
    grp.add_parser("two")
    leaves = cc.leaf_commands(root)
    assert [s[0] for s in leaves] == [("solo",), ("grp", "one"), ("grp", "two")]
    assert ("grp", "uno") in leaves[1], "an alias is a spelling of its leaf, not a second leaf"
    # placeholder entries drop the operand; a prefix entry covers every leaf under it; the
    # alias spelling reaches the same leaf; an entry may not be empty.
    assert cc._matches(("grp", "one", "<name>"), leaves[1])
    assert cc._matches(("grp", "uno"), leaves[1])
    assert cc._matches(("grp",), leaves[1]) and cc._matches(("grp",), leaves[2])
    assert not cc._matches(("grp", "one"), leaves[2])
    assert not cc._matches(("<name>",), leaves[0])


def test_documents_state_the_numbers_the_code_produces():
    assert cc.problems(_REPO) == []
    counts = cc.compute()
    for name, keys in cc.DOCUMENTS.items():
        text = (_REPO / name).read_text(encoding="utf-8")
        for key in keys:
            stated = {m.group("value") for m in cc._INLINE.finditer(text) if m.group("key") == key}
            assert stated == {str(counts[key])}, f"{name} states {key} as {stated}"


@pytest.fixture()
def copy_of_documents(tmp_path):
    for name in cc.DOCUMENTS:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(_REPO / name, tmp_path / name)
    shutil.copytree(_REPO / "rust", tmp_path / "rust", dirs_exist_ok=True, ignore=_ignore_build)
    return tmp_path


def _ignore_build(_dir, names):
    return [n for n in names if n in {"target", "src", "tests", "fixtures"}]


def test_a_stale_figure_a_bare_figure_and_a_missing_marker_each_fail(copy_of_documents):
    counts = cc.compute()
    readme = copy_of_documents / "rust/README.md"
    original = readme.read_text(encoding="utf-8")
    assert cc.problems(copy_of_documents, counts) == []

    stale = original.replace(
        f"<!-- cc:leaves -->{counts['leaves']}<!-- /cc -->", "<!-- cc:leaves -->150<!-- /cc -->", 1
    )
    assert stale != original
    readme.write_text(stale, encoding="utf-8")
    assert any("differ from the code" in p for p in cc.problems(copy_of_documents, counts))

    bare = original.replace(
        f"<!-- cc:groups -->{counts['groups']}<!-- /cc --> command groups",
        f"{counts['groups']} command groups",
        1,
    )
    readme.write_text(bare, encoding="utf-8")
    found = cc.problems(copy_of_documents, counts)
    assert any("outside a marker" in p for p in found)
    assert any("no <!-- cc:groups --> marker" in p for p in found)

    # A table edited by hand differs from the generated one as well.
    cutover = copy_of_documents / "rust/CUTOVER.md"
    text = cutover.read_text(encoding="utf-8")
    row = f"| `work-order` | {counts['per_group']['work-order'][0]} |"
    assert row in text, "the table row the test edits is not in the document"
    cutover.write_text(text.replace(row, "| `work-order` | 1 |", 1), "utf-8")
    readme.write_text(original, encoding="utf-8")
    assert any("CUTOVER" in p for p in cc.problems(copy_of_documents, counts))


def test_a_malformed_marker_or_a_restated_figure_in_any_wording_fails(copy_of_documents):
    counts = cc.compute()
    readme = copy_of_documents / "rust/README.md"
    original = readme.read_text(encoding="utf-8")
    leaves = f"<!-- cc:leaves -->{counts['leaves']}<!-- /cc -->"
    unrouted = f"<!-- cc:unrouted -->{counts['unrouted']}<!-- /cc --> do not."
    assert leaves in original and unrouted in original
    assert cc.problems(copy_of_documents, counts) == []

    def problems_with(text: str) -> list[str]:
        readme.write_text(text, encoding="utf-8")
        return cc.problems(copy_of_documents, counts)

    # A typo in a marker hides a stale figure from --write; the key is still stated elsewhere, so
    # no "missing marker" saves it. Every shape of typo is its own failure.
    for malformed in (
        "<!--cc:leaves-->150<!-- /cc -->",
        "<!-- cc:leaves -->150<!--/cc-->",
        "<!-- cc:leaves -->150<!-- /cc>",
        "<!-- cc:leaves -->150",
        "150<!-- /cc -->",
        "<!--  CC:leaves -->150<!-- /cc -->",
        "<!-- cc :leaves -->150<!-- /cc -->",
        "<!-- cc:Leaves -->150<!-- /cc -->",
    ):
        found = problems_with(original.replace(leaves, malformed, 1))
        assert any("malformed count marker" in p for p in found), (malformed, found)
    # A figure restated in words the old detector did not know: a bare number in the sentence that
    # states the counts, and a number beside a counted noun anywhere in the document.
    in_sentence = (
        ("77 do not.", original.replace(unrouted, "77 do not.", 1)),
        ("78 do not.", original.replace(unrouted, "78 do not.", 1)),
        (
            "a stale figure in the prose of a counting paragraph",
            original.replace("route to Rust today", "route to Rust today, 78 of them", 1),
        ),
    )
    for label, text in in_sentence:
        assert text != original, label
        found = problems_with(text)
        assert any("outside a marker" in p for p in found), (label, found)
    for sentence in (
        "The tree has 150 leaf commands in all.",
        "150 commands",
        "There are 156 commands.",
        "Of the 78 leaf commands, some route.",
        "150 of the leaf commands route.",
        "A total of 35 groups.",
        "The remaining 77 unrouted ones.",
        "78 routed.",
        "150 LEAVES",
    ):
        found = problems_with(original + "\n\n" + sentence + "\n")
        assert any("outside a marker" in p for p in found), (sentence, found)

    # What is not a restated count stays legal: an explanation in parentheses or in code, a number
    # that counts something else, and a number in words.
    for fine in (
        "The router costs 8 ms and `exit 78` means decline.",
        "Thirty leaf commands are answered by one crate.",
        "A command's exit code is 2 (78 means decline).",
    ):
        assert problems_with(original + "\n\n" + fine + "\n") == [], fine
    readme.write_text(original, encoding="utf-8")
    assert cc.problems(copy_of_documents, counts) == []


def _problems_with(root: Path, counts, name: str, text: str) -> list[str]:
    (root / name).write_text(text, encoding="utf-8")
    return cc.problems(root, counts)


def _each_document_reports_by_name(root: Path, counts, tail: str, variants) -> None:
    """Append each `variants` marker typo to each document in turn; the report must name that document."""
    for name in cc.DOCUMENTS:
        original = (root / name).read_text(encoding="utf-8")
        for typo in variants:
            found = _problems_with(root, counts, name, original + tail.format(typo))
            (root / name).write_text(original, encoding="utf-8")
            mine = [p for p in found if p.startswith(f"{name}: malformed count marker")]
            assert mine, (name, typo, found)
            others = [p for p in found if "malformed count marker" in p and p not in mine]
            assert others == [], f"{name} reported as another document: {others}"
    assert cc.problems(root, counts) == []


def test_a_fence_typo_in_each_document_is_reported_by_name(copy_of_documents):
    """A typo in a ``cc-table`` fence is a failure naming the document it is in.

    Only CUTOVER.md carries the generated table, so its own fences are mistyped in place; README.md
    carries none, so a stray mistyped fence line is added to it (and to CUTOVER.md again, which
    has to name CUTOVER.md and not the other file). Each document is restored before the next is
    mutated: a typo left in one hid the other's from an assertion that looked at both.
    """
    counts = cc.compute()
    root = copy_of_documents
    assert cc.problems(root, counts) == []
    fences = ("<!-- cc-table:begin", "<!-- cc-table:end")
    cutover = root / "rust/CUTOVER.md"
    original = cutover.read_text(encoding="utf-8")
    for fence in fences:
        assert fence in original, f"{fence} is no longer in CUTOVER.md; the test edits it"
        found = _problems_with(
            root,
            counts,
            "rust/CUTOVER.md",
            original.replace(fence, fence.replace("<!-- ", "<!--"), 1),
        )
        cutover.write_text(original, encoding="utf-8")
        assert any(p.startswith("rust/CUTOVER.md: malformed count marker") for p in found), found
        assert not any(p.startswith("rust/README.md") for p in found), found
    _each_document_reports_by_name(
        root,
        counts,
        "\n\n{}\n",
        ("<!--cc-table:begin -->", "<!-- cc-table:end", "<!--cc-table:end -->"),
    )


def test_an_open_marker_typo_alone_is_reported(copy_of_documents):
    """An open tag mistyped with no close tag after it is a failure naming the document.

    Every typo variant of the marker test leaves a ``<!-- /cc -->`` behind, which is flagged on its
    own, so a fragment pattern that missed the open tag (one that required the space after the
    comment opener, or the close tag) still passed. Here the close tag is absent, and the value is
    absent or a stale figure: nothing but the open tag can give it away.
    """
    counts = cc.compute()
    _each_document_reports_by_name(
        copy_of_documents,
        counts,
        "\n\nSee {} for the total.\n",
        (
            "<!--cc:leaves-->150",
            "<!--cc:leaves-->",
            "<!-- cc:leaves->150",
            "<!--  cc:leaves -->150",
            "<!--cc:routed -->",
            "<!-- CC:leaves -->150",  # the marker pattern is case-insensitive on purpose
        ),
    )


#: Phrasings of a restated figure outside a marker that the guard refuses, in a paragraph with no
#: marker. The comment on each is the rule that catches it.
_GUARDED_IN_PLAIN_PARAGRAPH = (
    "There are 150 leaf commands.",  # number, up to two words, noun
    "150 commands",
    "150-leaf commands.",  # hyphen joins number and noun
    "150 **leaf** commands.",  # emphasis between number and noun
    "150 __leaf__ commands.",
    "150 `leaf` commands.",  # code marks between number and noun
    "Leaf commands: 150.",  # noun, ':' / '=' / '|', number, with or without a full stop
    "Leaf commands: 150",
    "Total leaves = 150",
    "| Leaf commands | 150 |",
    "Groups: 35.",
    "150+ leaf commands.",  # a lower bound is still a figure
    "Leaf commands - 150",  # a spaced dash
    "Leaf commands total: 150.",
    "leaf commands (150)",  # the figure in parentheses after its noun
    "The number of leaf commands is 150.",
    "150 of the leaf commands route.",  # two words between number and noun: the last guarded gap
    # A label word skips the number after it, not a count later in the same sentence.
    "Version 2 lists 156 commands.",
    "Phase 2 routes 78 commands.",
    "Phase 2 has 155 leaf commands.",
    "See PR 1118 for 156 leaf commands.",
    "Exit 78 on 150 leaf commands.",
    "Section 3 counts 155 leaf commands.",
    "Line 3 says 150 leaf commands.",
    "Step 3: 150 leaf commands.",
)

#: Phrasings of a number that is not a restated figure: a label word before the number, a number
#: that counts something else, and a number in words.
_LEGAL_IN_PLAIN_PARAGRAPH = (
    "Exit 78 is a command decline.",
    "Step 3 routed the group by hand.",
    "Version 2 of the command parser.",
    "PR #1118 groups the changes.",
    "#1118 groups the changes.",
    "Issue 12 routed the command.",
    "The router costs 8 ms and `exit 78` means decline.",
    "Thirty leaf commands are answered by one crate.",
)

#: Phrasings the guard does NOT read, declared here so the gap is a decision and not a surprise; the
#: reason for each is in the module docstring of `core/gates/cutover_counts.py`. If one of these
#: starts to be flagged a gap closed: move it to the guarded list and edit that docstring.
_UNGUARDED_IN_PLAIN_PARAGRAPH = (
    "one hundred fifty leaf commands",  # spelled out: how a different fact is written down
    "150 or so of the many leaf commands",  # more than two words between number and noun
    "150 of the many leaf commands",  # three words: the first gap past the guarded two
    "78/156",  # a number with no counted noun, as the documents' own `401/400/202` answers
    "Exactly 78 of them route to Rust.",  # likewise: 16 of them are tests in the README
    "| 150 | Leaf commands |",  # number in a table cell before the cell naming the noun
)

_MARKER = "<!-- cc:leaves -->{}<!-- /cc --> leaf commands"

#: In a paragraph that carries a marker every number outside parentheses and code spans is read.
_GUARDED_IN_MARKER_PARAGRAPH = (
    "Exactly 78 route to Rust.",
    "78 of them route to Rust.",
    "That makes 78.",  # a number that ends the sentence
    "Leaf commands: 150.",
    "Total leaves = 150",
)
_UNGUARDED_IN_MARKER_PARAGRAPH = (
    "(78 of them)",  # explanation in parentheses
    "A command exits with `78` when it declines.",  # explanation in a code span
    "(explained (see above) by 78 of them)",  # parentheses inside parentheses
    "`150`",
)


def test_restated_figure_phrasings_are_guarded_or_declared():
    """Which phrasings of a restated figure the guard refuses, and which it declares it does not read.

    Guarded, in a paragraph with no marker: a number then up to two words then a counted noun
    (`150 leaf commands`, `35 total groups`), the same hyphenated, with `+`, or with emphasis or
    code marks between (`150-leaf commands`, `150+ leaf commands`, `150 **leaf** commands`); a
    counted noun, optionally `total`, then `:`, `=`, `|` or a spaced dash then a number
    (`Leaf commands: 150.`, `Total leaves = 150`, `| Leaf commands | 150 |`, `Leaf commands - 150`,
    `Leaf commands total: 150`), or a number in parentheses (`leaf commands (150)`); and `the number
    of leaf commands is 150`. A number after a label word (`Exit 78`, `Step 3`, `Version 2`,
    `PR #1118`) is not a restated figure and is skipped, but a count later in the same sentence is
    still read (`Phase 2 routes 78 commands`). In a paragraph that carries a marker: every number
    outside parentheses and code spans is read, labelled or not, whether or not a full stop
    follows it.

    Declared unguarded (each is asserted not to be flagged, so this list cannot go stale): a number
    in words, three or more words between number and noun, a bare number with no counted noun
    (`78/156`, `Exactly 78 of them route`) in a paragraph with no marker, a number in a table cell
    apart from its noun, and, in a paragraph with a marker, a number in parentheses or in code.
    """
    for phrase in _GUARDED_IN_PLAIN_PARAGRAPH:
        assert cc.bare_figures(f"Intro.\n\n{phrase}\n\nOutro."), f"not guarded: {phrase!r}"
    for phrase in _LEGAL_IN_PLAIN_PARAGRAPH:
        assert (
            cc.bare_figures(f"Intro.\n\n{phrase}\n\nOutro.") == []
        ), f"wrongly refused: {phrase!r}"
    for phrase in _UNGUARDED_IN_PLAIN_PARAGRAPH:
        found = cc.bare_figures(f"Intro.\n\n{phrase}\n\nOutro.")
        assert found == [], f"{phrase!r} is now guarded ({found}): move it and edit the docstring"
    for phrase in _GUARDED_IN_MARKER_PARAGRAPH:
        found = cc.bare_figures(f"{_MARKER.format(155)}. {phrase}\n")
        assert found, f"not guarded beside a marker: {phrase!r}"
    for phrase in _UNGUARDED_IN_MARKER_PARAGRAPH:
        found = cc.bare_figures(f"{_MARKER.format(155)}. {phrase}\n")
        assert (
            found == []
        ), f"{phrase!r} beside a marker is now guarded ({found}): edit the docstring"


#: One case per detector mutant that survived the cases above, each the only phrasing that tells the
#: mutant from the real rule. The comment says what the mutant did.
_KILLERS_OF_THE_REMAINING_MUTANTS = (
    # Without the leading-digit test, the label before a noun-first match (`Version commands: 150`)
    # skipped the figure as if it were `Version 2 ...`.
    "Version commands: 150.",
    "Phase groups: 35",
    "Exit leaf commands = 150",
    # `the number of ... is N`: each of its nouns, verbs and the two-word gap.
    "The count of leaf commands is 150.",
    "The total of leaf commands is 150.",
    "The number of leaf commands are 150.",
    "The number of leaf commands was 150.",
    "The number of leaf commands were 150.",
    "The number of all leaf commands is 150.",  # two words before the noun, the most read
    "The number of top level groups is 35.",
    # Spaces inside the parentheses, either side, and none before them.
    "leaf commands ( 150 )",
    "leaf commands ( 150)",
    "leaf commands (150 )",
    "leaf commands(150)",
    # A spaced plus: a lower bound is still a figure.
    "150 + leaf commands",
    "150  +  leaf commands",
    "150 +  leaf commands",
)

#: Harmless sentences the guard still refuses: nothing in them tells a restated figure from a
#: different count in the same shape. Declared so refusing them is a decision, with the module
#: docstring; if one stops being refused, a gap opened or closed: move it and edit that docstring.
_REFUSED_THOUGH_HARMLESS = (
    "Commands - 2 per line are shown.",
    "Leaf - 3 levels deep node.",
    "Order of 4 groups matter?",
    "Unrouted: 0 left.",
)

#: Wordings that stay unread: the `number of ... is N` rule reads two words before the noun, no more.
_NOT_READ_REMAINING = (
    "The number of all the leaf commands is 150.",  # three words before the noun
    "The number of leaf commands is about 150.",
)


def test_the_remaining_detector_mutants_are_killed_or_declared():
    """The spaced-plus and spaced-parenthesis spellings are guarded; each survivor has its case.

    Each phrasing in `_KILLERS_OF_THE_REMAINING_MUTANTS` is refused by exactly the part of the
    detector a mutant removes, so reintroducing the defect fails here: dropping the leading-digit
    test, any of `count`/`total`/`are`/`was`/`were`, the two-word gap, the spaces inside or
    before the parentheses, or the spaced plus. The harmless sentences the guard refuses and the
    wording it does not read are declared, not left to surprise.
    """
    for phrase in _KILLERS_OF_THE_REMAINING_MUTANTS:
        found = cc.bare_figures(f"Intro.\n\n{phrase}\n\nOutro.")
        assert found, f"not guarded: {phrase!r}"
    for phrase in _REFUSED_THOUGH_HARMLESS:
        found = cc.bare_figures(f"Intro.\n\n{phrase}\n\nOutro.")
        assert (
            found
        ), f"{phrase!r} is no longer refused: move it to the legal list, edit the docstring"
    for phrase in _NOT_READ_REMAINING:
        found = cc.bare_figures(f"Intro.\n\n{phrase}\n\nOutro.")
        assert found == [], f"{phrase!r} is now guarded ({found}): edit the docstring"
    # The label rule still skips the number after a label word, so the killers above are not just
    # a detector that stopped skipping labels.
    assert cc.bare_figures("Intro.\n\nExit 78 is a command decline.\n\nOutro.") == []


def test_a_restated_figure_is_refused_by_the_document_it_is_in(copy_of_documents):
    """A guarded phrasing makes `problems` fail with the document named, in either document."""
    counts = cc.compute()
    for name in cc.DOCUMENTS:
        original = (copy_of_documents / name).read_text(encoding="utf-8")
        found = _problems_with(
            copy_of_documents, counts, name, original + "\n\nLeaf commands: 150.\n"
        )
        (copy_of_documents / name).write_text(original, encoding="utf-8")
        assert any(p.startswith(f"{name}: a count stated outside a marker") for p in found), found
    assert cc.problems(copy_of_documents, counts) == []


def test_a_route_to_a_command_argparse_lacks_is_reported(monkeypatch):
    monkeypatch.setattr(
        ds_route, "ROUTED_ARGS", frozenset({*ds_route.ROUTED_ARGS, ("no-such-command",)})
    )
    assert ("ROUTED_ARGS", "no-such-command") in cc.compute()["dangling"]


def test_crate_names_in_the_readme_exist_in_the_workspace():
    readme = (_REPO / "rust/README.md").read_text(encoding="utf-8")
    crates = cc.workspace_crates(_REPO / "rust")
    assert len(crates) >= 10 and crates["ds-cli"] == {"ds-rs"}
    assert cc.crate_problems(readme, crates) == []

    # A crate renamed in the workspace, one removed from it, one added to it, and one declared
    # unlisted on purpose: each is told apart.
    renamed = {("ds-store2" if n == "ds-store" else n): b for n, b in crates.items()}
    found = cc.crate_problems(readme, renamed)
    assert any("`ds-store`, which is no workspace crate" in p for p in found)
    assert any("`ds-store2` is not named" in p for p in found)

    removed = {n: b for n, b in crates.items() if n != "ds-golden"}
    assert any(
        "`ds-golden`, which is no workspace" in p for p in cc.crate_problems(readme, removed)
    )

    added = {**crates, "ds-brand-new": set()}
    assert any("`ds-brand-new` is not named" in p for p in cc.crate_problems(readme, added))
    declared = readme + "\n<!-- crates-unlisted: ds-brand-new -->\n"
    assert cc.crate_problems(declared, added) == []
    contradicted = readme + "\n<!-- crates-unlisted: ds-store -->\n"
    assert any("unlisted and also names it" in p for p in cc.crate_problems(contradicted, crates))
