"""No tracked document names a repository path that is not in the tree.

DEF-10 deleted ``tools/``, the 18.1 backfill scripts, the dual-canonical join tools and the
expansion layer, and verifying it found the documents still naming them: STRUCTURE.md said
``scripts/`` and ``tools/`` held operator maintenance scripts, docs/DATABASE.md named the deleted
backfill, a template shipped for a validator that had been deleted. Every other check in the
repository compares code with code; nothing compared a document with the tree, so a deletion left
its mentions behind and they were found by accident.

This reads every tracked document, extracts each token that starts with one of the repository's
top-level source directories (``core/ scripts/ tools/ interfaces/ rust/ canonical/``), and fails on
a token that names neither a tracked file nor a directory holding one. The allowances are few, each
has a reason, and each is itself checked: an allowance that no longer excuses anything is a failure,
so the list cannot rot into a blanket.

Why those allowances, and no more:

* CHANGELOG.md records what the tree looked like when each entry was written; a deleted file is
  exactly what it should name.
* docs/architecture/aspirational-schema-debt.md opens with a banner saying it is a historical log of
  past and resolved schema mismatches and not the live schema; its tables name the modules and
  migrations of the day they were found. The test requires the banner, so the file cannot stay
  excused after it stops saying so.
* An HTML comment is review-comment history ("Last reviewed 2026-09-25 - pack-split ..."): each is
  a dated note about the tree of its day, kept as an audit trail and not rendered. It is not a claim
  about the tree now.
* ``tools/list`` and ``tools/call`` are Model Context Protocol method names, not paths.
* ``rust/target/`` is cargo's build output; it is untracked by design and a document may say where
  the built binary lands.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parents[2]

_TOP = ("core", "scripts", "tools", "interfaces", "rust", "canonical")
# A path starts a token; one preceded by a word character, `.`, `/`, `-` or `~` is the tail of a
# longer path (`rust/ds-cli/tools/x.py` contains `tools/x.py`), which the longer token covers.
_TOKEN = re.compile(r"(?<![\w./~-])((?:" + "|".join(_TOP) + r")/[\w.\-/]*)([*<>{}\[$]?)")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)

# Whole files that describe the tree as it was.
HISTORICAL_FILES = {
    "CHANGELOG.md": (
        "records the tree as each entry was written; a deleted path is what it names",
        None,
    ),
    "docs/architecture/aspirational-schema-debt.md": (
        "a log of past schema mismatches, in the tree of the day each was found",
        "HISTORICAL DEBT LOG",
    ),
}
# Tokens that are not paths.
NOT_PATHS = {
    "tools/list": "Model Context Protocol method name",
    "tools/call": "Model Context Protocol method name",
}
# Directory prefixes that are build output: untracked by design.
BUILD_OUTPUT = {
    "rust/target/": "cargo build output; never tracked, and a document may say where the binary lands",
}

_DOCUMENT_SUFFIXES = {".md", ".yaml", ".yml", ".mmd", ".json"}


def tracked_files(repo: Path = REPO_ROOT) -> list[str]:
    listed = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z"], check=True, capture_output=True
    ).stdout.decode("utf-8")
    return [p for p in listed.split("\0") if p]


def is_document(path: str) -> bool:
    """A tracked `.md` file anywhere outside tests/, and the data documents under docs/ and templates/."""
    pure = PurePosixPath(path)
    if pure.parts[0] == "tests":
        return False
    if pure.suffix == ".md":
        return True
    return pure.parts[0] in {"docs", "templates"} and pure.suffix in _DOCUMENT_SUFFIXES


def _exists(path: str, files: set[str], dirs: set[str]) -> bool:
    path = path.rstrip("/")
    if path in files or path in dirs:
        return True
    # `core/analytics/duckdb_store.connect_analytics` names a function in a module.
    stem, dot, _ = path.rpartition(".")
    return bool(dot) and f"{stem}.py" in files


def dead_paths(text: str, files: set[str], dirs: set[str]) -> list[tuple[int, str]]:
    """(line, path) for each repository path in `text` that is not in the tree.

    A token cut by a placeholder or glob (`canonical/skills/*/x`) is checked up to its last whole
    directory, which is what the document must at least have right.
    """
    text = _COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        for match in _TOKEN.finditer(line):
            token, cut = match.group(1), match.group(2)
            if cut:
                token = token[: token.rfind("/") + 1]
            else:
                token = token.rstrip(".-")
            if token in NOT_PATHS or token.startswith(tuple(BUILD_OUTPUT)):
                continue
            if not _exists(token, files, dirs):
                found.append((number, token))
    return found


def dead_paths_in_repo(
    repo: Path = REPO_ROOT, historical: dict | None = None
) -> dict[str, list[tuple[int, str]]]:
    historical = HISTORICAL_FILES if historical is None else historical
    files = set(tracked_files(repo))
    dirs = {str(parent) for f in files for parent in PurePosixPath(f).parents}
    hits = {}
    for path in sorted(files):
        if path in historical or not is_document(path):
            continue
        text = (repo / path).read_text(encoding="utf-8", errors="replace")
        found = dead_paths(text, files, dirs)
        if found:
            hits[path] = found
    return hits


def _report(hits: dict[str, list[tuple[int, str]]]) -> str:
    return "\n".join(f"{doc}:{n}: {p}" for doc, found in hits.items() for n, p in found)


def test_no_document_names_a_path_that_does_not_exist():
    hits = dead_paths_in_repo()
    assert not hits, "documents name paths that are not in the tree:\n" + _report(hits)


def _git_repo(root: Path, documents: dict[str, str]) -> Path:
    """A throwaway repository whose tracked files are `documents`, plus the files they may name."""
    for name, text in documents.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    return root


def test_a_planted_dead_path_is_refused(tmp_path):
    repo = _git_repo(
        tmp_path,
        {
            "core/real.py": "",
            "scripts/run.py": "",
            # The three shapes DEF-10 left behind: a deleted directory, a deleted file, a glob
            # under a deleted directory.
            "README.md": "Operator scripts live in `scripts/` and `tools/`.\n",
            "docs/a.md": "See core/ghost.py for the writer.\nAnd `canonical/skills/*/x.md`.\n",
            "templates/t.yaml": "# validated by interfaces/cli/validator.py\n",
        },
    )
    hits = dead_paths_in_repo(repo, historical={})
    assert hits == {
        "README.md": [(1, "tools/")],
        "docs/a.md": [(1, "core/ghost.py"), (2, "canonical/skills/")],
        "templates/t.yaml": [(1, "interfaces/cli/validator.py")],
    }


def test_what_is_in_the_tree_or_reasonably_excused_is_not_refused(tmp_path):
    repo = _git_repo(
        tmp_path,
        {
            "core/real.py": "",
            "core/pkg/mod.py": "",
            "README.md": (
                "`core/real.py`, the package core/pkg/, the function `core/real.connect`,\n"
                "a glob `core/pkg/*.py`, a longer path rust/ds-x/tools/y.py is reported once, not twice.\n"
                "The MCP methods tools/list and tools/call, built to rust/target/release/ds-rs.\n"
                "<!-- Last reviewed: core/deleted.py, tools/gone/\n     still history -->\n"
            ),
            "CHANGELOG.md": "Removed tools/old.py and scripts/old.sh.\n",
            "tests/note.md": "tools/not_a_document.py\n",
        },
    )
    hits = dead_paths_in_repo(repo, historical={"CHANGELOG.md": ("history", None)})
    # `rust/ds-x/tools/y.py` is the one real miss, reported whole and not again as its `tools/y.py` tail.
    assert hits == {"README.md": [(2, "rust/ds-x/tools/y.py")]}


def test_a_comment_hides_only_itself(tmp_path):
    repo = _git_repo(tmp_path, {"README.md": "<!-- core/a.py -->\ncore/b.py\n"})
    assert dead_paths_in_repo(repo, historical={}) == {"README.md": [(2, "core/b.py")]}


def test_every_allowance_is_still_needed():
    """An allowance that excuses nothing is a blanket waiting for the next stale path."""
    files = set(tracked_files())
    for path, (reason, banner) in HISTORICAL_FILES.items():
        assert path in files, f"{path} is excused ({reason}) but is not tracked"
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        if banner:
            assert banner in text, f"{path} is excused as historical but no longer says so"
        dirs = {str(parent) for f in files for parent in PurePosixPath(f).parents}
        assert dead_paths(text, files, dirs), f"{path} names no dead path; drop its allowance"

    used_tokens, used_prefixes = set(), set()
    for path in files:
        if not is_document(path):
            continue
        text = _COMMENT.sub("", (REPO_ROOT / path).read_text(encoding="utf-8", errors="replace"))
        for match in _TOKEN.finditer(text):
            token = match.group(1).rstrip(".-")
            used_tokens.update(t for t in NOT_PATHS if token == t)
            used_prefixes.update(p for p in BUILD_OUTPUT if token.startswith(p))
    assert used_tokens == set(NOT_PATHS), f"unused: {set(NOT_PATHS) - used_tokens}"
    assert used_prefixes == set(BUILD_OUTPUT), f"unused: {set(BUILD_OUTPUT) - used_prefixes}"
