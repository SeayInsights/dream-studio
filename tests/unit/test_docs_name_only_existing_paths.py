"""No tracked document names a repository path that is not in the tree.

DEF-10 deleted ``tools/``, the 18.1 backfill scripts, the dual-canonical join tools and the
expansion loader, and verifying it found the documents still naming them: STRUCTURE.md said
``scripts/`` and ``tools/`` held operator maintenance scripts, docs/DATABASE.md named the deleted
backfill, a template shipped for a validator that had been deleted. Every other check in the
repository compares code with code; nothing compared a document with the tree, so a deletion left
its mentions behind and they were found by accident.

This reads every tracked document (every ``.md`` outside tests/, the data documents under docs/ and
templates/, the workflow YAML under .github/ and the policy manifests under canonical/policies/,
comments included) and fails on a path under one of the repository's top-level source directories
(``core scripts tools interfaces rust canonical``) that names neither a tracked file nor a
directory holding one.

What counts as a path, and what does not:

* A path may be written ``core/x.py``, ``./core/x.py``, ``../core/x.py``, ``/core/x.py``,
  ``core\\x.py``, ``C:\\repo\\core\\x.py``, inside a link, an emphasis mark, a bracket, an angle
  bracket, or as a ``github.com/SeayInsights/dream-studio/blob/<ref>/core/x.py`` URL. A trailing
  ``:27`` or ``[0]`` is not part of it. ``..`` is resolved, so ``rust/target/../../core/x.py`` is
  ``core/x.py``.
* A ``[...]`` inside the token is a pattern (``migrations/0[3-9][0-9]_``): only its directory is
  checked. A trailing ``[0]`` is an index and is dropped.
* ``core/{a,b}.py`` is checked as both files. A glob (``core/*/x.py``, ``core/x*.py``) must match at
  least one tracked file or directory; only a ``*`` inside the token is a glob (a leading or
  trailing one is Markdown emphasis).
* ``core/pkg/mod.connect`` names a function in a module only when ``core/pkg/mod.py`` exists and
  ``connect`` is not the extension of any tracked file, so ``core/pkg/__init__.md`` is not excused.
* A token with no extension, or a bare top-level directory (``core/runtime`` or ``tools/`` in a
  sentence), is prose, not a claim about the tree, unless it is in a code span, a fenced block or a
  data file.
* Text after ``e.g.`` or ``for example`` on a line is an example, not a claim.
* A path through ``__pycache__`` or the like is generated state; ``.gitkeep`` names its directory.

Allowances, few and each reasoned; the ones that are lists are checked for staleness against the
documents that are NOT themselves excused, so one excused file cannot keep another allowance alive:

* CHANGELOG.md records what the tree looked like when each entry was written.
* docs/architecture/aspirational-schema-debt.md opens with a banner saying it is a historical log of
  resolved schema mismatches and not the live schema; the test requires the banner.
* An HTML comment that is dated review history (it begins with "review" or "last reviewed", or has
  an ISO date on its first line) describes the tree of its day. Any other comment is read like text,
  and a ``<!--`` with no ``-->`` within 40 lines is not a comment and hides nothing.
* ``tools/list`` and ``tools/call`` are Model Context Protocol method names, not paths.
* ``rust/target/`` is cargo's build output; it is untracked by design.
"""

from __future__ import annotations

import itertools
import posixpath
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

TOP = ("core", "scripts", "tools", "interfaces", "rust", "canonical")

# Whole files that describe the tree as it was: path -> (reason, banner the file must still carry).
HISTORICAL_FILES: dict[str, tuple[str, str | None]] = {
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
# Path segments that are generated state wherever they appear.
GENERATED_SEGMENTS = {"__pycache__", ".pytest_cache", ".mypy_cache", "node_modules"}

COMMENT_LINES = 40  # a `<!--` with no `-->` this close is prose, not a comment

_DATA_SUFFIXES = {".md", ".yaml", ".yml", ".mmd", ".json"}
# fmt: off
_FILE_EXTENSIONS = {
    "py", "md", "yaml", "yml", "json", "sql", "toml", "rs", "sh", "ps1", "txt", "j2", "mmd",
    "cfg", "ini", "lock", "html", "css", "js", "ts", "bat", "cmd", "yar", "sample",
}
# fmt: on

_RUN = re.compile(r"[\w.\-/\\~*{},<>\[\]:$]+")
_OWN_URL = re.compile(
    r"https?://(?:www\.)?github\.com/SeayInsights/dream-studio/(?:blob|tree|raw)/[^/\s]+/"
    r"([^\s<>)\]\"'`#?]+)"
)
_EXAMPLE = re.compile(r"\be\.g\.|\bfor (?:example|instance)\b", re.IGNORECASE)
_CODE_SPAN = re.compile(r"`[^`]*`")
_FENCE = re.compile(r"^\s*(```|~~~)")
_COMMENT_OPEN = "<!--"
_REVIEW_HISTORY = re.compile(r"\s*(?:last\s+reviewed|review)|[^\n]*\b\d{4}-\d{2}-\d{2}\b", re.I)


@dataclass(frozen=True)
class Tree:
    files: frozenset[str]
    dirs: frozenset[str]
    suffixes: frozenset[str]

    @classmethod
    def of(cls, files) -> "Tree":
        files = frozenset(files)
        dirs = frozenset(str(p) for f in files for p in PurePosixPath(f).parents)
        suffixes = frozenset(PurePosixPath(f).suffix.lstrip(".") for f in files)
        return cls(files, dirs, suffixes - {""})

    def matches(self, pattern: str) -> bool:
        """A glob (`*` stays inside one segment, `**` crosses them) with at least one hit."""
        regex = re.compile(
            "".join(
                ".*" if part == "**" else "[^/]*" if part == "*" else re.escape(part)
                for part in re.split(r"(\*\*|\*)", re.sub(r"\*{3,}", "**", pattern))
            )
        )
        return any(regex.fullmatch(e) for e in itertools.chain(self.files, self.dirs))


def tracked_files(repo: Path = REPO_ROOT) -> list[str]:
    listed = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z"], check=True, capture_output=True
    ).stdout.decode("utf-8")
    return [p for p in listed.split("\0") if p]


def is_document(path: str) -> bool:
    """A document: `.md` outside tests/; data documents under docs/ and templates/; the workflow
    YAML under .github/; the policy manifests under canonical/policies/."""
    pure = PurePosixPath(path)
    if pure.parts[0] == "tests":
        return False
    if pure.suffix == ".md":
        return True
    if pure.parts[0] in {"docs", "templates"}:
        return pure.suffix in _DATA_SUFFIXES
    if pure.parts[0] == ".github":
        return pure.suffix in {".yml", ".yaml"}
    return pure.parts[:2] == ("canonical", "policies") and pure.suffix in {".yml", ".yaml"}


def _mask_review_history(text: str) -> str:
    """Blank the dated review comments, keeping the line count; any other comment stays text."""
    out, at = [], 0
    while (start := text.find(_COMMENT_OPEN, at)) != -1:
        after = start + len(_COMMENT_OPEN)
        end = text.find("-->", after)
        body = text[after:end]
        if end == -1 or body.count("\n") > COMMENT_LINES or not _REVIEW_HISTORY.match(body):
            out.append(text[at:after])
            at = after
            continue
        out.append(text[at:start])
        out.append("\n" * text[start : end + 3].count("\n"))
        at = end + 3
    out.append(text[at:])
    return "".join(out)


def _split_commas(token: str) -> list[str]:
    parts, depth, current = [], 0, ""
    for ch in token:
        depth += ch == "{"
        depth -= ch == "}"
        if ch == "," and depth <= 0:
            parts.append(current)
            current = ""
        else:
            current += ch
    return [*parts, current]


def _expand_braces(token: str) -> list[str]:
    match = re.search(r"\{([^{}]*)\}", token)
    if not match:
        return [token]
    head, tail = token[: match.start()], token[match.end() :]
    return [e for option in match.group(1).split(",") for e in _expand_braces(head + option + tail)]


def _candidates(run: str) -> list[tuple[str, bool]]:
    """The repo-relative paths a whitespace-free run names, each with whether it is explicit.

    Explicit means it cannot be a word of prose: it has a file extension, or is a directory with
    something under its top-level directory.
    """
    run = run.replace("\\", "/")
    run = re.sub(r"^[*<>\[]+", "", run)
    char_class = re.search(r"\[[^\]]*\](?=[\w.\-/*\[])", run)
    if char_class:  # `migrations/0[3-9][0-9]_`: a pattern, so only its directory is a claim
        run = run[: run.rfind("/", 0, char_class.start()) + 1]
    run = run.split("[", 1)[0]  # `core/x.py[0]`: an index is not part of the path
    run = run.rstrip("*<>.,:;-]")
    drive = re.match(r"^[A-Za-z]:/", run)
    if drive:
        segments = run[drive.end() :].split("/")
        hit = next((i for i, s in enumerate(segments) if s in TOP), None)
        if hit is None:
            return []
        run = "/".join(segments[hit:])
    run = run.split(":", 1)[0]
    out = []
    for part in _split_commas(run):
        part = re.sub(r"^(?:\.{1,2}/|/)+", "", part)
        part = re.sub(r"<[^<>/]*>|\$\{?\w+\}?", "*", part)
        for token in _expand_braces(part):
            slash = token.endswith("/")
            token = posixpath.normpath(token) if token else token
            if token.split("/", 1)[0] not in TOP or not ("/" in token or slash):
                continue
            leaf = token.rsplit("/", 1)[-1]
            ext = leaf.rpartition(".")[2] if "." in leaf.lstrip(".") else ""
            # `tools/` alone is a word of prose unless it sits in code; `core/pkg/` is a path.
            explicit = (slash and "/" in token) or ext in _FILE_EXTENSIONS
            out.append((token + ("/" if slash else ""), explicit))
    return out


def _exists(token: str, tree: Tree) -> bool:
    path = token.rstrip("/")
    if PurePosixPath(path).name == ".gitkeep":
        path = str(PurePosixPath(path).parent)
    if "*" in path:
        return tree.matches(path)
    if path in tree.files or path in tree.dirs:
        return True
    # `core/analytics/duckdb_store.connect_analytics` names a function in a module.
    stem, dot, tail = path.rpartition(".")
    return (
        bool(dot)
        and tail.isidentifier()
        and tail not in tree.suffixes
        and f"{stem}.py" in tree.files
    )


@dataclass
class Used:
    """Which list allowances a scan relied on."""

    not_paths: set[str]
    build_output: set[str]


def dead_paths(
    text: str,
    tree: Tree,
    *,
    markdown: bool = True,
    used: Used | None = None,
) -> list[tuple[int, str]]:
    """(line, path) for each repository path in `text` that is not in the tree."""
    used = used if used is not None else Used(set(), set())
    found, fenced = [], False
    for number, line in enumerate(_mask_review_history(text).splitlines(), 1):
        if markdown and _FENCE.match(line):
            fenced = not fenced
            continue
        line = line.replace("\\_", "_")
        runs = [(m.group(1), -1) for m in _OWN_URL.finditer(line)]
        runs += [(m.group(0), m.start()) for m in _RUN.finditer(line)]
        example = _EXAMPLE.search(line)
        spans = [m.span() for m in _CODE_SPAN.finditer(line)]
        for run, start in runs:
            if example and start >= example.end():
                continue
            code = (
                start == -1  # a URL names a path on purpose
                or fenced
                or not markdown
                or any(a <= start < b for a, b in spans)
            )
            for token, explicit in _candidates(run):
                if token.rstrip("/") in NOT_PATHS:
                    used.not_paths.add(token.rstrip("/"))
                    continue
                prefix = next((p for p in BUILD_OUTPUT if token.startswith(p)), None)
                if prefix:
                    used.build_output.add(prefix)
                    continue
                if not (code or explicit):
                    continue
                if GENERATED_SEGMENTS & set(token.split("/")):
                    continue
                if not _exists(token, tree):
                    found.append((number, token))
    return found


def dead_paths_in_repo(
    repo: Path = REPO_ROOT, historical: dict | None = None, used: Used | None = None
) -> dict[str, list[tuple[int, str]]]:
    historical = HISTORICAL_FILES if historical is None else historical
    tree = Tree.of(tracked_files(repo))
    hits = {}
    for path in sorted(tree.files):
        if path in historical or not is_document(path):
            continue
        text = (repo / path).read_text(encoding="utf-8", errors="replace")
        found = dead_paths(text, tree, markdown=path.endswith(".md"), used=used)
        if found:
            hits[path] = found
    return hits


def stale_allowances(repo: Path = REPO_ROOT, historical: dict | None = None) -> list[str]:
    """Every allowance that excuses nothing, so the lists cannot rot into a blanket.

    The excused documents are left out of the usage scan: CHANGELOG.md names every allowed token
    and would keep each one alive on its own.
    """
    historical = HISTORICAL_FILES if historical is None else historical
    tree = Tree.of(tracked_files(repo))
    stale = []
    for path, (reason, banner) in historical.items():
        if path not in tree.files:
            stale.append(f"{path} is excused ({reason}) but is not tracked")
            continue
        text = (repo / path).read_text(encoding="utf-8", errors="replace")
        if banner and banner not in text:
            stale.append(f"{path} is excused as historical but no longer says {banner!r}")
        if not dead_paths(text, tree, markdown=path.endswith(".md")):
            stale.append(f"{path} names no dead path; drop its allowance")
    used = Used(set(), set())
    dead_paths_in_repo(repo, historical, used)
    stale += [
        f"NOT_PATHS entry {token!r} is used by no document"
        for token in NOT_PATHS
        if token not in used.not_paths
    ]
    stale += [
        f"BUILD_OUTPUT entry {prefix!r} is used by no document"
        for prefix in BUILD_OUTPUT
        if prefix not in used.build_output
    ]
    return stale


def _git_repo(root: Path, documents: dict[str, str]) -> Path:
    """A throwaway repository whose tracked files are `documents`."""
    for name, text in documents.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    return root


def _report(hits: dict[str, list[tuple[int, str]]]) -> str:
    return "\n".join(f"{doc}:{n}: {p}" for doc, found in hits.items() for n, p in found)


def test_no_document_names_a_path_that_does_not_exist():
    hits = dead_paths_in_repo()
    assert not hits, "documents name paths that are not in the tree:\n" + _report(hits)


# ---------------------------------------------------------------------------------------------
# The scanner itself, against a tree it is given.
# ---------------------------------------------------------------------------------------------

_TREE = Tree.of(
    [
        "core/real.py",
        "core/pkg/mod.py",
        "core/pkg/__init__.py",
        "core/event_store/a.py",
        "core/event_store/b.py",
        "scripts/run.py",
        "rust/ds-x/tools/y.py",
        "interfaces/cli/ds.py",
        "canonical/policies/p.yaml",
        "docs/x.md",
    ]
)


def _dead(text: str, markdown: bool = True) -> list[str]:
    return [token for _, token in dead_paths(text, _TREE, markdown=markdown)]


def test_a_planted_dead_path_is_refused(tmp_path):
    repo = _git_repo(
        tmp_path,
        {
            "core/real.py": "",
            "scripts/run.py": "",
            # The shapes DEF-10 left behind: a deleted directory in a code block, a deleted file,
            # a glob under a deleted directory, and the same in the places that are not Markdown.
            "README.md": "```text\nscripts/, tools/   maintenance\n```\n",
            "docs/a.md": "See core/ghost.py for the writer.\nAnd `canonical/skills/*/x.md`.\n",
            "templates/t.yaml": "# validated by interfaces/cli/validator.py\n",
            ".github/workflows/ci.yml": "# see interfaces/cli/impact_tests_gate.py\n",
            "canonical/policies/pre-push.yaml": "# culled with core/gates/rule_registry.py\n",
        },
    )
    assert dead_paths_in_repo(repo, historical={}) == {
        ".github/workflows/ci.yml": [(1, "interfaces/cli/impact_tests_gate.py")],
        "README.md": [(2, "tools/")],
        "canonical/policies/pre-push.yaml": [(1, "core/gates/rule_registry.py")],
        "docs/a.md": [(1, "core/ghost.py"), (2, "canonical/skills/*/x.md")],
        "templates/t.yaml": [(1, "interfaces/cli/validator.py")],
    }


def test_documents_are_the_markdown_the_data_files_the_workflows_and_the_policies():
    for path in [
        "README.md",
        "core/event_store/migrations/README.md",
        "docs/a/b.yaml",
        "templates/t.json",
        ".github/workflows/ci.yml",
        ".github/PULL_REQUEST_TEMPLATE.md",
        "canonical/policies/pre-push.yaml",
    ]:
        assert is_document(path), path
    for path in ["tests/unit/x.md", "core/x.py", "canonical/rules.yml", "rust/Cargo.toml"]:
        assert not is_document(path), path


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see ../core/ghost.py", ["core/ghost.py"]),
        ("see ./core/ghost.py", ["core/ghost.py"]),
        ("see /core/ghost.py", ["core/ghost.py"]),
        ("[the writer](../core/ghost.py)", ["core/ghost.py"]),
        ("core\\ghost.py", ["core/ghost.py"]),
        ("C:\\repo\\core\\ghost.py", ["core/ghost.py"]),
        ("Test-Path core\\pkg\\ghost.sql", ["core/pkg/ghost.sql"]),
        ("**core/ghost.py**", ["core/ghost.py"]),
        ("*core/ghost.py*", ["core/ghost.py"]),
        ("<core/ghost.py>", ["core/ghost.py"]),
        ("core/ghost.py[0]", ["core/ghost.py"]),
        ("core/ghost.py:27", ["core/ghost.py"]),
        ("it is core/ghost.py.", ["core/ghost.py"]),
        ("it is core/ghost.py-", ["core/ghost.py"]),
        ("core/event_store/{a,c}.py", ["core/event_store/c.py"]),
        ("core/{real,ghost}.py", ["core/ghost.py"]),
        ("core/*/ghost.py", ["core/*/ghost.py"]),
        ("core/ghost*.py", ["core/ghost*.py"]),
        ("core/<name>/ghost.py", ["core/*/ghost.py"]),
        ("rust/target/../../core/ghost.py", ["core/ghost.py"]),
        ("core/pkg/__init__.md", ["core/pkg/__init__.md"]),
        ("`core/ghost`", ["core/ghost"]),
        ("`tools/`", ["tools/"]),
        (
            "https://github.com/SeayInsights/dream-studio/blob/main/core/ghost.py",
            ["core/ghost.py"],
        ),
        (
            "https://github.com/SeayInsights/dream-studio/tree/abc123/core/ghost/",
            ["core/ghost/"],
        ),
        ("core/ghost.py and scripts/ghost.py", ["core/ghost.py", "scripts/ghost.py"]),
        ("core/real.py,core/ghost.py", ["core/ghost.py"]),
    ],
)
def test_every_way_a_dead_path_is_written_is_refused(text, expected):
    assert _dead(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "**core/real.py**",
        "*core/real.py*",
        "<core/real.py>",
        "core/real.py[0]",
        "core/real.py:27",
        "see core/real.py.",
        "see core/real.py-",
        "see ../core/real.py and /core/real.py and C:\\repo\\core\\real.py",
        "core\\real.py",
        "core/event_store/{a,b}.py",
        "core/real.py,core/pkg/mod.py",
        "core/*/mod.py",
        "core/pkg/*",
        "core/pkg/",
        "core/pkg/mod.connect",
        "`core/pkg/mod.connect`",
        "core/event\\_store/a.py",
        "a glob core/event_store/*.py",
        "migrations `core/event_store/[ab].py` and `core/event_store/0[3-9][0-9]_x.py`",
        "rust/ds-x/tools/y.py",
        # prose, an example, generated state, a placeholder file, another repository
        "the core/runtime layer and core/new words, in tools/ and so on",
        "for example core/new_module.py, or e.g. scripts/other.py",
        "`core/__pycache__/real.cpython-312.pyc`",
        "`core/pkg/.gitkeep` keeps the directory",
        "see ../dream-studio-enterprise/core/ghost.py",
        "https://example.com/org/repo/blob/main/core/ghost.py",
        "https://github.com/SeayInsights/dream-agent-skills/blob/main/core/ghost.py",
        "the MCP methods tools/list and `tools/call`, built to rust/target/release/ds-rs",
        "built to `rust/target/release/ds-rs`",
        "~/.dream-studio/core/ghost.py and /home/me/core/ghost.py",
    ],
)
def test_what_is_in_the_tree_or_is_not_a_claim_is_not_refused(text):
    assert _dead(text) == []


def test_a_bare_word_is_read_when_it_is_code_and_not_when_it_is_prose():
    assert _dead("the core/runtime layer") == []
    assert _dead("`core/runtime`") == ["core/runtime"]
    assert _dead("```text\ncore/runtime\n```\n") == ["core/runtime"]
    assert _dead("core/runtime", markdown=False) == ["core/runtime"]
    assert _dead("we ship scripts/ and tools/ here") == []
    assert _dead("```text\n  scripts/, tools/   maintenance\n```") == ["tools/"]


def test_a_fence_hides_nothing_and_ends():
    assert _dead("```\ncore/ghost.py\n```\ncore/other.py\n") == ["core/ghost.py", "core/other.py"]


# ---------------------------------------------------------------------------------------------
# What a comment may hide.
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "comment",
    [
        "<!-- Last reviewed 2026-09-25 - pack-split: core/gone.py moved -->",
        "<!-- Reviewed 2026-07-05 - WO 6d978483: core/gone.py -->",
        "<!-- reviewed: 2026-05-30, migration 084 drops core/gone.py -->",
        "<!-- 2026-06-05: Wave 2 removed core/gone.py -->",
        "<!-- Phase 18.2.3 (2026-05-27) adds migrations and drops core/gone.py -->",
        "<!-- Last reviewed 2026-01-01\n     core/gone.py moved\n     in two lines -->",
    ],
)
def test_a_dated_review_comment_is_history_and_hides_its_paths(comment):
    assert _dead(comment) == []
    assert _dead(f"{comment}\ncore/ghost.py\n") == ["core/ghost.py"]
    # the line numbers after it are the document's own
    assert dead_paths(f"{comment}\ncore/ghost.py\n", _TREE) == [
        (comment.count("\n") + 2, "core/ghost.py")
    ]


@pytest.mark.parametrize(
    "comment",
    [
        "<!-- core/ghost.py is the writer -->",
        "<!-- TODO: core/ghost.py -->",
        "<!-- the writer's note: core/ghost.py -->",
        "<!--\ncore/ghost.py\n-->",
    ],
)
def test_any_other_comment_is_read_like_text(comment):
    assert _dead(comment) == ["core/ghost.py"]


def test_a_stray_comment_opener_swallows_nothing():
    # No `-->` at all, even when what follows the opener reads like review history.
    assert _dead("a <!-- stray\ncore/ghost.py\n") == ["core/ghost.py"]
    assert _dead("<!-- Last reviewed 2026-01-01, never closed\ncore/ghost.py\n") == [
        "core/ghost.py"
    ]
    # A `-->` far away, as an arrow in a diagram.
    far = "a <!-- stray\n" + "filler\n" * (COMMENT_LINES + 5) + "x --> y\ncore/ghost.py\n"
    assert _dead(far) == ["core/ghost.py"]
    # A `-->` close by is an arrow, and what it closes is not a review comment.
    assert _dead("a <!-- stray core/ghost.py\nx --> y\n") == ["core/ghost.py"]
    # A review comment that runs past the bound is not trusted either.
    long_review = (
        "<!-- Last reviewed 2026-01-01\n" + "filler\n" * (COMMENT_LINES + 5) + "core/x.py -->"
    )
    assert _dead(long_review) == ["core/x.py"]


# ---------------------------------------------------------------------------------------------
# The allowances are checked, and the check is itself checked.
# ---------------------------------------------------------------------------------------------

_USES_EVERY_ALLOWANCE = (
    "The MCP methods tools/list and tools/call; built to rust/target/release/x.\n"
)
_BANNER = "HISTORICAL DEBT LOG"


def test_the_real_allowances_are_all_still_needed():
    assert stale_allowances() == []


def test_an_allowance_used_by_a_data_file_or_a_workflow_is_used(tmp_path):
    repo = _git_repo(tmp_path, {"docs/x.yaml": "# " + _USES_EVERY_ALLOWANCE})
    assert stale_allowances(repo, historical={}) == []
    repo = _git_repo(tmp_path / "b", {".github/workflows/ci.yml": "# " + _USES_EVERY_ALLOWANCE})
    assert stale_allowances(repo, historical={}) == []


def test_an_allowance_only_an_excused_file_uses_is_stale(tmp_path):
    repo = _git_repo(
        tmp_path,
        {
            "CHANGELOG.md": _USES_EVERY_ALLOWANCE + "and core/gone.py\n",
            "README.md": "no allowed token here\n",
        },
    )
    historical = {"CHANGELOG.md": ("history", None)}
    assert sorted(stale_allowances(repo, historical)) == [
        "BUILD_OUTPUT entry 'rust/target/' is used by no document",
        "NOT_PATHS entry 'tools/call' is used by no document",
        "NOT_PATHS entry 'tools/list' is used by no document",
    ]


def test_each_list_allowance_is_checked_on_its_own(tmp_path):
    repo = _git_repo(tmp_path, {"README.md": "only tools/list and `tools/call` here\n"})
    assert stale_allowances(repo, historical={}) == [
        "BUILD_OUTPUT entry 'rust/target/' is used by no document"
    ]
    repo = _git_repo(tmp_path / "b", {"README.md": "only rust/target/x and `tools/call`\n"})
    assert stale_allowances(repo, historical={}) == [
        "NOT_PATHS entry 'tools/list' is used by no document"
    ]


def test_an_excused_file_must_be_tracked_say_so_and_name_a_dead_path(tmp_path):
    historical = {"debt.md": ("a log", _BANNER)}
    uses = {"README.md": _USES_EVERY_ALLOWANCE}

    absent = _git_repo(tmp_path / "a", uses)
    assert stale_allowances(absent, historical) == ["debt.md is excused (a log) but is not tracked"]

    no_banner = _git_repo(tmp_path / "b", {**uses, "debt.md": "old: core/gone.py\n"})
    assert stale_allowances(no_banner, historical) == [
        "debt.md is excused as historical but no longer says 'HISTORICAL DEBT LOG'"
    ]

    nothing_dead = _git_repo(
        tmp_path / "c",
        {**uses, "debt.md": f"{_BANNER}\nnames only core/real.py\n", "core/real.py": ""},
    )
    assert stale_allowances(nothing_dead, historical) == [
        "debt.md names no dead path; drop its allowance"
    ]

    fine = _git_repo(tmp_path / "d", {**uses, "debt.md": f"{_BANNER}\nold: core/gone.py\n"})
    assert stale_allowances(fine, historical) == []
    # and an excused file is not read for dead paths
    assert dead_paths_in_repo(fine, historical) == {}
