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
    # The fences of the generated table are markers too (the table is in CUTOVER.md).
    cutover = copy_of_documents / "rust/CUTOVER.md"
    table_text = cutover.read_text(encoding="utf-8")
    for fence in ("<!-- cc-table:begin", "<!-- cc-table:end"):
        assert fence in table_text
        cutover.write_text(table_text.replace(fence, fence.replace("<!-- ", "<!--"), 1), "utf-8")
        found = cc.problems(copy_of_documents, counts)
        assert any("malformed count marker" in p for p in found), (fence, found)
    cutover.write_text(table_text, encoding="utf-8")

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
