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
    """Leaf paths by a deliberately different walk: through `_name_parser_map`, not `choices`."""
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not subs:
        yield path
        return
    for name, child in subs[0]._name_parser_map.items():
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
    assert row in text
    cutover.write_text(text.replace(row, "| `work-order` | 35 |", 1), "utf-8")
    readme.write_text(original, encoding="utf-8")
    assert any("CUTOVER" in p for p in cc.problems(copy_of_documents, counts))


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
