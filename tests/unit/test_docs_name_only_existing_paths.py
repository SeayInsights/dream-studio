"""No tracked document names a repository path that is not in the tree.

DEF-10 deleted ``tools/``, the 18.1 backfill scripts, the dual-canonical join tools and the
expansion loader, and verifying it found the documents still naming them: STRUCTURE.md said
``scripts/`` and ``tools/`` held operator maintenance scripts, docs/DATABASE.md named the deleted
backfill, a template shipped for a validator that had been deleted. Every other check in the
repository compares code with code; nothing compared a document with the tree, so a deletion left
its mentions behind and they were found by accident.

This reads the tracked documents (see `is_document`) and fails on a path under one of the
repository's top-level source directories (``core scripts tools interfaces rust canonical
emitters``) that names neither a tracked file nor a directory holding one. It is wired into the
blocking pre-push gate `pin-tests` and the `pr-smoke` job; a test below fails if either reference
is removed.

Documents read: every ``.md`` outside tests/; ``.md .yaml .yml .mmd .json .txt .j2 .html`` under
docs/ and templates/; the workflow YAML under .github/; the YAML under canonical/policies/. The
kinds deliberately NOT read are in ``DECLARED_UNREAD`` with the reason for each, and a test pins
that list, so adding a kind to either side is an edit someone has to make on purpose. DEF-38 widens
the directories read; this file does not.

What counts as a path, and what does not:

* A path may be written ``core/x.py``, ``./core/x.py``, ``../core/x.py``, ``/core/x.py``,
  ``core\\x.py``, ``C:\\repo\\core\\x.py``, ``$REPO/core/x.py``, ``<repo>/core/x.py``,
  ``dream-studio/core/x.py`` or ``a/core/x.py`` (a git diff), inside a link, an emphasis mark
  (``*``, ``_``, ``__``, ``~~``), an HTML tag, a bracket, an angle bracket, a mermaid node
  (``A[core/x.py]``, ``A-->core/x.py``), or as a URL of this repository
  (``github.com/SeayInsights/dream-studio/blob/<ref>/core/x.py``, the ``raw`` and
  ``raw.githubusercontent.com`` forms, with or without a scheme, any case, a ref containing ``/``),
  or ``file:///``. A trailing ``:27`` or ``[0]`` is not part of it. ``..`` is resolved, so
  ``rust/target/../../core/x.py`` is ``core/x.py``. A URL of any other host, and a VCS fragment such
  as ``git+https://host/repo#subdirectory=core/x.py``, names another repository and is not read.
* A ``[...]`` inside the token is a pattern (``migrations/0[3-9][0-9]_``): only its directory is
  checked. A trailing ``[0]`` is an index and is dropped.
* ``core/{a,b}.py`` is checked as both files, up to 256 expansions; more is reported as too complex
  to check, as is a token longer than 2048 characters or a glob segment longer than 255. A glob (``core/*/x.py``, ``core/x*.py``,
  ``core/**/x.py``) must match at least one tracked file or directory; only a ``*`` inside the token
  is a glob (a leading or trailing one is Markdown emphasis).
* A last segment with a ``.name`` suffix is file-like: it must exist, or be ``module.name`` where
  ``module.py`` exists and defines ``name`` (``core/analytics/duckdb_store.connect_analytics``).
  ``core/pkg/mod.ghost`` and ``core/pkg/__init__.md`` therefore fail.
* A token with no suffix, or a bare top-level directory (``core/runtime`` or ``tools/`` in a
  sentence), is prose, not a claim about the tree, unless it is in a code span (backticks or
  ``<code>``), a fenced block or a data file.
* Text after ``e.g.`` or ``for example`` up to the end of that clause (``;``, or a ``.`` before a
  space or the line end) is an example, not a claim.
* A path through ``__pycache__`` or the like is generated state; ``.gitkeep`` names its directory.

Allowances, few and each reasoned; the ones that are lists are checked for staleness against the
documents that are NOT themselves excused, so one excused file cannot keep another allowance alive:

* CHANGELOG.md records what the tree looked like when each entry was written.
* docs/architecture/aspirational-schema-debt.md opens with a banner saying it is a historical log of
  resolved schema mismatches and not the live schema; the test requires the banner.
* An HTML comment with an ISO date in the first 300 characters of its first line is review history:
  it describes the tree of its day. Any other comment, with or without the word "review", is read
  like text, and a ``<!--`` with no ``-->`` within 40 lines is not a comment and hides nothing.
* ``tools/list`` and ``tools/call`` are Model Context Protocol method names, not paths.
* ``rust/target/`` is cargo's build output; it is untracked by design.
"""

from __future__ import annotations

import fnmatch
import posixpath
import re
import subprocess
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

TOP = ("core", "scripts", "tools", "interfaces", "rust", "canonical", "emitters")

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
# Kinds of file that are not read, with the reason, and whether one is tracked today. A test pins
# this table: a tracked file of a listed kind must not be a document, and a listed kind that has no
# file today must keep having none, so a new CODEOWNERS or .html file forces a decision.
DECLARED_UNREAD: dict[str, tuple[str, bool]] = {
    "*.toml": (
        "pyproject.toml and the Cargo manifests are read by their tools, which fail on a bad "
        "path; their comments are not documents",
        True,
    ),
    "requirements*.txt": (
        "dependency pins read by pip; a comment naming a path is not a claim a reader acts on",
        True,
    ),
    "canonical/rules.yml": (
        "the rule register, whose `enforced_by` nodes core.gates.rule_enforcement resolves; "
        "its `source:` and prose fields deliberately record rules whose subject is gone",
        True,
    ),
    "CODEOWNERS": ("ownership globs for GitHub, which does not require them to match", False),
    "*.html": ("none is tracked; read it once one is, under docs/ or templates/", False),
    "canonical/skills/*": ("no such directory: agent and skill authority left Studio", False),
}
# Path segments that are generated state wherever they appear.
GENERATED_SEGMENTS = {"__pycache__", ".pytest_cache", ".mypy_cache", "node_modules"}

COMMENT_LINES = 40  # a `<!--` with no `-->` this close is prose, not a comment
DATE_WINDOW = 300  # a review comment states its date within this many characters of its start
MAX_RUN = 2048  # a whitespace-free token longer than this is reported, not parsed
MAX_EXPANSIONS = 256  # brace alternatives per token
MAX_SEGMENT = 255  # a glob segment longer than any file name
TOO_COMPLEX = "<too complex to check>"

DOCS_DATA_SUFFIXES = {".md", ".yaml", ".yml", ".mmd", ".json", ".txt", ".j2", ".html"}

_TOP_RE = "|".join(TOP)
_TOP_SLASH = tuple(f"{t}/" for t in TOP)
_MAYBE = re.compile(rf"(?:{_TOP_RE})[/\\]")
_RUN = re.compile(r"[\w.\-/\\~*{},<>\[\]:$%]+")
_SPLIT_AT = re.compile(rf"(?<=[\[\]<>])(?=(?:{_TOP_RE})/)")
_PREFIX = re.compile(
    r"(?:(?:\.{1,2}|<[^<>/]*>|\$\{?\w+\}?|%\w+%|a|b|repo|dream-studio(?:-clean)?)?/)*"
)
_WRAP = re.compile(r"\*+|_+|~~")
_PLACEHOLDER = re.compile(r"<[^<>/]*>|\$\{?\w+\}?|%\w+%")
_URL = re.compile(r"[A-Za-z][\w+.-]*://\S+")
_OWN_URL = re.compile(
    r"(?<![\w.-])(github\.com|raw\.githubusercontent\.com)/seayinsights/dream-studio(?:\.git)?/"
    r"(?:(blob|tree|raw)/)?([^\s<>)\]\"'`#?]+)",
    re.IGNORECASE,
)
_FILE_URL = re.compile(r"file:///(\S+)", re.IGNORECASE)
_TAG = re.compile(
    r"</?(?:code|b|i|em|strong|a|span|pre|kbd|tt|p|li|td|th|tr|u|s|del|sub|sup|br|div|h[1-6])"
    r"\b[^<>]*>",
    re.IGNORECASE,
)
_EXAMPLE = re.compile(r"\be\.g\.|\bfor (?:example|instance)\b", re.IGNORECASE)
_CLAUSE_END = re.compile(r";|\.(?=\s|$)")
_CODE_SPAN = re.compile(r"`[^`]*`|<code>[^<]*</code>", re.IGNORECASE)
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_FILE_LIKE = re.compile(r"\.[A-Za-z]\w*$")


class _TooComplex(Exception):
    """A token that cannot be checked in bounded time."""


def _wild(pattern: str, name: str) -> bool:
    """`*` matches any run of characters inside one segment; nothing else is special."""
    p = n = mark = 0
    star = -1
    while n < len(name):
        if p < len(pattern) and pattern[p] == "*":
            star, mark, p = p, n, p + 1
        elif p < len(pattern) and pattern[p] == name[n]:
            p, n = p + 1, n + 1
        elif star != -1:
            p, mark = star + 1, mark + 1
            n = mark
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


def _join(node: str, name: str) -> str:
    return f"{node}/{name}" if node else name


class Tree:
    """The tracked files, the directories holding them, and (when given a reader) their text."""

    def __init__(self, files, read=None):
        self.files = frozenset(files)
        self.dirs = frozenset(str(p) for f in self.files for p in PurePosixPath(f).parents) - {"."}
        self.children: dict[str, set[str]] = {}
        for f in self.files:
            parts = f.split("/")
            for i, part in enumerate(parts):
                self.children.setdefault("/".join(parts[:i]), set()).add(part)
        self._read = read
        self._text: dict[str, str] = {}
        self._globs: dict[str, bool] = {}

    @classmethod
    def of(cls, files, read=None) -> "Tree":
        return cls(files, read)

    def has(self, path: str) -> bool:
        return path in self.files or path in self.dirs

    def defines(self, module: str, name: str) -> bool:
        """Whether `module` (a tracked file) defines `name` at its top level or as a method."""
        if module not in self.files or self._read is None:
            return False
        if module not in self._text:
            self._text[module] = self._read(module)
        escaped = re.escape(name)
        return bool(
            re.search(
                rf"^[ \t]*(?:async[ \t]+def|def|class)[ \t]+{escaped}\b"
                rf"|^[ \t]*{escaped}[ \t]*(?::[^=\n]*)?=",
                self._text[module],
                re.MULTILINE,
            )
        )

    def matches(self, pattern: str) -> bool:
        """A glob with at least one tracked file or directory behind it.

        `*` stays inside one segment and `**` is a whole segment crossing any number of them. The
        walk is over the tree of names, not over every path, and visits each (segment, node) pair
        once, so a hostile pattern costs the size of the tree and not more.
        """
        if pattern not in self._globs:
            self._globs[pattern] = self._walk(pattern)
        return self._globs[pattern]

    def _walk(self, pattern: str) -> bool:
        segments: list[str] = []
        for segment in pattern.split("/"):
            if len(segment) > MAX_SEGMENT:
                raise _TooComplex
            segments.append(segment)
        stack, seen = [(0, "")], set()
        while stack:
            index, node = stack.pop()
            if (index, node) in seen:
                continue
            seen.add((index, node))
            if index == len(segments):
                return True
            segment, kids = segments[index], self.children.get(node, ())
            if segment == "**":
                stack.append((index + 1, node))
                stack.extend((index, _join(node, k)) for k in kids)
            elif "*" in segment:
                stack.extend((index + 1, _join(node, k)) for k in kids if _wild(segment, k))
            elif segment in kids:
                stack.append((index + 1, _join(node, segment)))
        return False


def tracked_files(repo: Path = REPO_ROOT) -> list[str]:
    listed = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z"], check=True, capture_output=True
    ).stdout.decode("utf-8")
    return [p for p in listed.split("\0") if p]


def _reader(repo: Path):
    def read(path: str) -> str:
        return (repo / path).read_text(encoding="utf-8", errors="replace")

    return read


def is_document(path: str) -> bool:
    """A document: `.md` outside tests/; data documents under docs/ and templates/; the workflow
    YAML under .github/; the YAML under canonical/policies/. See DECLARED_UNREAD for the rest."""
    pure = PurePosixPath(path)
    if pure.parts[0] == "tests":
        return False
    if pure.suffix == ".md":
        return True
    if pure.parts[0] in {"docs", "templates"}:
        return pure.suffix in DOCS_DATA_SUFFIXES
    if pure.parts[0] == ".github":
        return pure.suffix in {".yml", ".yaml"}
    return pure.parts[:2] == ("canonical", "policies") and pure.suffix in {".yml", ".yaml"}


def _mask_review_history(text: str) -> str:
    """Blank the dated review comments, keeping the line count; any other comment stays text.

    Linear: each opener asks one binary search for the next close and one for its line count, and
    looks at no more than DATE_WINDOW characters.
    """
    if "<!--" not in text:
        return text
    closes = [m.start() for m in re.finditer("-->", text)]
    newlines = [m.start() for m in re.finditer("\n", text)]
    out, at = [], 0
    while (start := text.find("<!--", at)) != -1:
        after = start + 4
        k = bisect_left(closes, after)
        if k == len(closes):
            break  # nothing closes this opener, nor any later one
        end = closes[k]
        first = bisect_left(newlines, after)
        eol = newlines[first] if first < len(newlines) else len(text)
        limit = min(eol, end, after + DATE_WINDOW)
        nested = text.find("<!--", after, limit)  # a later opener starts its own comment
        head = text[after : limit if nested == -1 else nested]
        if bisect_left(newlines, end) - first > COMMENT_LINES or not _DATE.search(head):
            out.append(text[at:after])
            at = after
            continue
        out.append(text[at:start])
        out.append("\n" * (bisect_left(newlines, end + 3) - bisect_left(newlines, start)))
        at = end + 3
    out.append(text[at:])
    return "".join(out)


def _split_commas(token: str) -> list[str]:
    parts, depth, begin = [], 0, 0
    for i, ch in enumerate(token):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        elif ch == "," and depth <= 0:
            parts.append(token[begin:i])
            begin = i + 1
    return [*parts, token[begin:]]


def _expand_braces(token: str) -> list[str]:
    """Every alternative of the `{a,b}` groups in `token`, nested ones included.

    Iterative, so a long run of `{` cannot exhaust the stack, and capped, so twenty groups of two
    cannot become a million strings. An unbalanced brace leaves the token as written.
    """
    if "{" not in token or "}" not in token:
        return [token]
    stack: list[tuple[list[str], list[list[str]]]] = []
    current, alternatives, begin = [""], [], 0
    for i, ch in enumerate(token):
        if ch not in "{}," or (not stack and ch != "{"):
            continue
        literal, begin = token[begin:i], i + 1
        current = [s + literal for s in current]
        if ch == "{":
            stack.append((current, alternatives))
            current, alternatives = [""], []
        elif ch == ",":
            alternatives.append(current)
            current = [""]
        else:
            alternatives.append(current)
            group = [s for alternative in alternatives for s in alternative]
            before, alternatives = stack.pop()
            if len(before) * len(group) > MAX_EXPANSIONS:
                raise _TooComplex
            current = [b + g for b in before for g in group]
    if stack:
        return [token]
    return [s + token[begin:] for s in current]


def _class_directory(segment: str) -> str | None:
    """`migrations/0[3-9][0-9]_x` -> `migrations/`: the directory before the first `[...]` that is
    followed by more of the name. None when there is no such class (`x.py[0]` is an index)."""
    start = segment.find("[")
    while start != -1:
        close = segment.find("]", start)
        if close == -1:
            return None
        if close + 1 < len(segment) and re.match(r"[\w.\-/*\[]", segment[close + 1]):
            return segment[: segment.rfind("/", 0, start) + 1]
        start = segment.find("[", close + 1)
    return None


def _drive_tail(path: str) -> str:
    """`C:/repo/core/x.py` -> `core/x.py`: from the first top-level directory on."""
    segments = path.split("/")
    hit = next((i for i, s in enumerate(segments) if s in TOP), None)
    return "" if hit is None else "/".join(segments[hit:])


def _one(segment: str) -> list[tuple[str, bool]]:
    marks = ""
    drive = re.match(r"[A-Za-z]:/", segment)
    if drive:
        segment = _drive_tail(segment[drive.end() :])
    for _ in range(4):
        segment = segment[_PREFIX.match(segment).end() :]
        wrapper = _WRAP.match(segment)
        if not wrapper:
            break
        marks, segment = marks + wrapper.group(), segment[wrapper.end() :]
    directory = _class_directory(segment)
    if directory is not None:
        segment = directory
    segment = segment.split("[", 1)[0].split(":", 1)[0]
    segment = segment.rstrip("<>.:-]" + "".join(c for c in "*_~" if c in marks))
    out = []
    for part in _split_commas(segment):
        part = _PLACEHOLDER.sub("*", part[_PREFIX.match(part).end() :])
        for token in _expand_braces(part):
            slash = token.endswith("/")
            token = posixpath.normpath(token) if token else token
            if token.split("/", 1)[0] not in TOP or not ("/" in token or slash):
                continue
            leaf = token.rsplit("/", 1)[-1]
            # `tools/` alone is a word of prose unless it sits in code; `core/pkg/` is a path.
            explicit = (slash and "/" in token) or bool(_FILE_LIKE.search(leaf))
            out.append((token + ("/" if slash else ""), explicit))
    return out


def _candidates(run: str) -> list[tuple[str, bool]]:
    """The repo-relative paths a whitespace-free run names, each with whether it is explicit.

    Explicit means it cannot be a word of prose: it has a file-like suffix, or is a directory with
    something under its top-level directory.
    """
    run = run.replace("\\", "/")
    if len(run) > MAX_RUN:
        head = run[_PREFIX.match(run).end() :]
        if head.startswith(_TOP_SLASH) or re.match(r"[A-Za-z]:/", run):
            raise _TooComplex
        return []
    starts = [0, *(m.start() for m in _SPLIT_AT.finditer(run))]
    ends = [*starts[1:], len(run)]
    return [c for a, b in zip(starts, ends) for c in _one(run[a:b])]


def _exists(token: str, tree: Tree) -> bool:
    path = token.rstrip("/")
    if PurePosixPath(path).name == ".gitkeep":
        path = str(PurePosixPath(path).parent)
    if "*" in path:
        return tree.matches(path)
    if tree.has(path):
        return True
    # `core/analytics/duckdb_store.connect_analytics` names a function in a module.
    stem, _, tail = path.rpartition(".")
    return tree.defines(f"{stem}.py", tail)


def _url_paths(line: str) -> list[str]:
    """The repository paths named by URLs of this repository, and by `file:///` URLs."""
    out = []
    for m in _OWN_URL.finditer(line):
        host, keyword, rest = m.group(1).lower(), m.group(2), m.group(3)
        skip = 1 if keyword or host.startswith("raw.") else 0  # the ref; it may contain `/`
        segments = rest.split("/")
        for i in range(skip, len(segments)):
            if segments[i] in TOP:
                out.append("/".join(segments[i:]))
                break
    for m in _FILE_URL.finditer(line):
        path = m.group(1)
        if re.match(r"[A-Za-z]:/", path):
            out.append(path)
            continue
        segments = path.split("/")
        repo = next((i for i, s in enumerate(segments) if s.startswith("dream-studio")), None)
        if repo is not None:
            out.append("/".join(segments[repo + 1 :]))
    return out


def _example_ranges(line: str) -> tuple[list[int], list[int]]:
    """Merged (starts, ends) of the example clauses: from `e.g.` to the end of the clause."""
    terminators = [m.start() for m in _CLAUSE_END.finditer(line)]
    ranges = []
    for m in _EXAMPLE.finditer(line):
        k = bisect_left(terminators, m.end())
        ranges.append((m.end(), terminators[k] if k < len(terminators) else len(line)))
    merged: list[list[int]] = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [a for a, _ in merged], [b for _, b in merged]


def _inside(position: int, starts: list[int], ends: list[int]) -> bool:
    i = bisect_right(starts, position) - 1
    return i >= 0 and position < ends[i]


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
    found: list[tuple[int, str]] = []
    fence: tuple[str, int] | None = None
    for number, line in enumerate(_mask_review_history(text).splitlines(), 1):
        if markdown and (marker := _FENCE.match(line)):
            ticks = marker.group(1)
            if fence is None:
                fence = (ticks[0], len(ticks))
            elif ticks[0] == fence[0] and len(ticks) >= fence[1]:
                fence = None
            continue
        if not _MAYBE.search(line):
            continue
        line = line.replace("\\_", "_")
        runs = [(path, -1) for path in _url_paths(line)]
        line = _URL.sub(lambda m: " " * len(m.group(0)), line)
        spans = [m.span() for m in _CODE_SPAN.finditer(line)]
        span_starts, span_ends = [a for a, _ in spans], [b for _, b in spans]
        line = _TAG.sub(lambda m: " " * len(m.group(0)), line)
        example_starts, example_ends = _example_ranges(line)
        runs += [(m.group(0), m.start()) for m in _RUN.finditer(line)]
        for run, start in runs:
            if start >= 0 and _inside(start, example_starts, example_ends):
                continue
            code = (
                start == -1  # a URL names a path on purpose
                or fence is not None
                or not markdown
                or _inside(start, span_starts, span_ends)
            )
            try:
                candidates = _candidates(run)
            except _TooComplex:
                found.append((number, f"{TOO_COMPLEX} {run[:40]}"))
                continue
            for token, explicit in candidates:
                if token.rstrip("/") in NOT_PATHS:
                    used.not_paths.add(token.rstrip("/"))
                    continue
                prefix = next((p for p in BUILD_OUTPUT if token.startswith(p)), None)
                if prefix:
                    used.build_output.add(prefix)
                    continue
                if not (code or explicit) or GENERATED_SEGMENTS & set(token.split("/")):
                    continue
                try:
                    present = _exists(token, tree)
                except _TooComplex:
                    found.append((number, f"{TOO_COMPLEX} {token[:40]}"))
                    continue
                if not present:
                    found.append((number, token))
    return found


def dead_paths_in_repo(
    repo: Path = REPO_ROOT, historical: dict | None = None, used: Used | None = None
) -> dict[str, list[tuple[int, str]]]:
    historical = HISTORICAL_FILES if historical is None else historical
    tree = Tree.of(tracked_files(repo), _reader(repo))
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
    tree = Tree.of(tracked_files(repo), _reader(repo))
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


def _git_repo(root: Path, documents: dict[str, str | bytes]) -> Path:
    """A throwaway repository whose tracked files are `documents`."""
    for name, text in documents.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            target.write_bytes(text)
        else:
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
# The kinds of file that are and are not documents.
# ---------------------------------------------------------------------------------------------


def test_documents_are_the_markdown_the_data_files_the_workflows_and_the_policies():
    for path in [
        "README.md",
        "core/event_store/migrations/README.md",
        "docs/a/b.yaml",
        "docs/a/b.yml",
        "docs/a.mmd",
        "docs/a.json",
        "docs/a.txt",
        "docs/a.j2",
        "docs/a.html",
        "templates/t.json",
        "templates/security/x.yaml.j2",
        ".github/workflows/ci.yml",
        ".github/workflows/ci.yaml",
        ".github/PULL_REQUEST_TEMPLATE.md",
        "canonical/policies/pre-push.yaml",
        "canonical/policies/x.yml",
    ]:
        assert is_document(path), path
    for path in [
        "tests/unit/x.md",
        "core/x.py",
        "canonical/rules.yml",
        "canonical/other/x.yaml",
        "rust/Cargo.toml",
        "pyproject.toml",
        "requirements.txt",
        "docs/a.toml",
        "docs/a.py",
        ".github/CODEOWNERS",
    ]:
        assert not is_document(path), path


def test_the_kinds_not_read_are_pinned_and_none_of_them_is_a_document():
    """Adding a kind to this table, or tracking a file of a kind that was absent, is a decision."""
    assert sorted(DECLARED_UNREAD) == [
        "*.html",
        "*.toml",
        "CODEOWNERS",
        "canonical/rules.yml",
        "canonical/skills/*",
        "requirements*.txt",
    ]
    tracked = tracked_files()
    for pattern, (reason, present) in DECLARED_UNREAD.items():
        assert reason.strip(), pattern
        matching = [
            f
            for f in tracked
            if fnmatch.fnmatchcase(f, pattern)
            or fnmatch.fnmatchcase(PurePosixPath(f).name, pattern)
        ]
        assert bool(matching) == present, f"{pattern}: tracked today = {bool(matching)}"
        assert not [f for f in matching if is_document(f)], pattern


# ---------------------------------------------------------------------------------------------
# The scanner itself, against a tree it is given.
# ---------------------------------------------------------------------------------------------

_SOURCES = {
    "core/pkg/mod.py": (
        "def connect():\n    pass\n\nasync def aconnect():\n    pass\n\n"
        "class Thing:\n    def method(self):\n        pass\n\nCONST = 1\nTYPED: int = 2\n"
        "# def commented(): ...\nconnect_extra = 3\n"
    ),
}
_TREE = Tree.of(
    [
        "core/real.py",
        "core/pkg/mod.py",
        "core/pkg/__init__.py",
        "core/event_store/a.py",
        "core/event_store/b.py",
        "core/data.json",
        "core/a.b.py",
        "scripts/run.py",
        "rust/ds-x/tools/y.py",
        "interfaces/cli/ds.py",
        "canonical/policies/p.yaml",
        "docs/x.md",
    ],
    read=lambda path: _SOURCES.get(path, ""),
)


def _dead(text: str, markdown: bool = True) -> list[str]:
    return [token for _, token in dead_paths(text, _TREE, markdown=markdown)]


def _timed(text: str, markdown: bool = True, limit: float = 5.0):
    began = time.perf_counter()
    found = dead_paths(text, _TREE, markdown=markdown)
    took = time.perf_counter() - began
    assert took < limit, f"{took:.1f}s for {len(text):,} characters"
    return found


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
            "docs/g.mmd": "graph TD\n  A[core/ghost.py] --> B[scripts/real_not.py]\n  C-->core/gone.py\n",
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
        "docs/g.mmd": [(2, "core/ghost.py"), (2, "scripts/real_not.py"), (3, "core/gone.py")],
        "templates/t.yaml": [(1, "interfaces/cli/validator.py")],
    }


def test_an_undecodable_byte_does_not_hide_a_dead_path(tmp_path):
    repo = _git_repo(tmp_path, {"README.md": b"\xff\xfe core/ghost.py\n"})
    assert dead_paths_in_repo(repo, historical={}) == {"README.md": [(1, "core/ghost.py")]}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # where it starts
        ("see ../core/ghost.py", ["core/ghost.py"]),
        ("see ./core/ghost.py", ["core/ghost.py"]),
        ("see /core/ghost.py", ["core/ghost.py"]),
        ("see ../../core/ghost.py", ["core/ghost.py"]),
        ("[the writer](../core/ghost.py)", ["core/ghost.py"]),
        ("core\\ghost.py", ["core/ghost.py"]),
        ("C:\\repo\\core\\ghost.py", ["core/ghost.py"]),
        ("C:\\repo\\scripts\\x\\core\\real.py", ["scripts/x/core/real.py"]),
        ("Test-Path core\\pkg\\ghost.sql", ["core/pkg/ghost.sql"]),
        ("$REPO/core/ghost.py", ["core/ghost.py"]),
        ("${REPO}/core/ghost.py", ["core/ghost.py"]),
        ("%REPO%\\core\\ghost.py", ["core/ghost.py"]),
        ("<repo>/core/ghost.py", ["core/ghost.py"]),
        ("dream-studio/core/ghost.py", ["core/ghost.py"]),
        ("dream-studio-clean/core/ghost.py", ["core/ghost.py"]),
        ("repo/core/ghost.py", ["core/ghost.py"]),
        ("--- a/core/ghost.py", ["core/ghost.py"]),
        ("+++ b/core/ghost.py", ["core/ghost.py"]),
        # what wraps it
        ("**core/ghost.py**", ["core/ghost.py"]),
        ("*core/ghost.py*", ["core/ghost.py"]),
        ("_core/ghost.py_", ["core/ghost.py"]),
        ("__core/ghost.py__", ["core/ghost.py"]),
        ("~~core/ghost.py~~", ["core/ghost.py"]),
        ("<core/ghost.py>", ["core/ghost.py"]),
        ("<code>core/ghost.py</code>", ["core/ghost.py"]),
        ("<b>core/ghost.py</b>", ["core/ghost.py"]),
        ("<B>core/ghost.py</B>", ["core/ghost.py"]),
        ("A[core/ghost.py]", ["core/ghost.py"]),
        ("A-->core/ghost.py", ["core/ghost.py"]),
        ("core/ghost.py[0]", ["core/ghost.py"]),
        ("core/ghost.py:27", ["core/ghost.py"]),
        ("it is core/ghost.py.", ["core/ghost.py"]),
        ("it is core/ghost.py-", ["core/ghost.py"]),
        ("core/real.py,core/ghost.py", ["core/ghost.py"]),
        # braces, globs, placeholders
        ("core/event_store/{a,c}.py", ["core/event_store/c.py"]),
        ("core/{real,ghost}.py", ["core/ghost.py"]),
        ("core/{pkg/{mod,gone},real}.py", ["core/pkg/gone.py"]),
        ("core/{real.py,ghost.py}", ["core/ghost.py"]),
        ("core/*/ghost.py", ["core/*/ghost.py"]),
        ("core/ghost*.py", ["core/ghost*.py"]),
        ("core/**/ghost.py", ["core/**/ghost.py"]),
        ("core/pkg/m*x.py", ["core/pkg/m*x.py"]),
        ("core/<name>/ghost.py", ["core/*/ghost.py"]),
        ("core/$NAME/ghost.py", ["core/*/ghost.py"]),
        ("core/${NAME}/ghost.py", ["core/*/ghost.py"]),
        ("core/%NAME%/ghost.py", ["core/*/ghost.py"]),
        ("core/nodir/gh[ab]ost.py", ["core/nodir/"]),
        ("rust/target/../../core/ghost.py", ["core/ghost.py"]),
        # what the name is
        ("core/ghost.csv", ["core/ghost.csv"]),
        ("core/ghost.jsonl", ["core/ghost.jsonl"]),
        ("core/ghost.db", ["core/ghost.db"]),
        ("core/ghost.tsx", ["core/ghost.tsx"]),
        ("core/ghost.xml", ["core/ghost.xml"]),
        ("core/ghost.pyi", ["core/ghost.pyi"]),
        ("core/ghost.bak", ["core/ghost.bak"]),
        ("core/GHOST.PY", ["core/GHOST.PY"]),
        ("core/real.PY", ["core/real.PY"]),
        ("core/pkg/__init__.md", ["core/pkg/__init__.md"]),
        ("core/pkg/__init__.ghost", ["core/pkg/__init__.ghost"]),
        ("core/pkg/mod.ghost", ["core/pkg/mod.ghost"]),
        ("core/pkg/mod.commented", ["core/pkg/mod.commented"]),
        ("core/pkg/mod.connect_", ["core/pkg/mod.connect_"]),
        ("core/data.connect", ["core/data.connect"]),
        ("core/real.connect", ["core/real.connect"]),
        ("`core/ghost`", ["core/ghost"]),
        ("`tools/`", ["tools/"]),
        # URLs of this repository
        (
            "https://github.com/SeayInsights/dream-studio/blob/main/core/ghost.py",
            ["core/ghost.py"],
        ),
        (
            "https://github.com/SeayInsights/dream-studio/tree/abc123/core/ghost/",
            ["core/ghost/"],
        ),
        (
            "https://github.com/SeayInsights/dream-studio/raw/main/core/ghost.py",
            ["core/ghost.py"],
        ),
        (
            "https://raw.githubusercontent.com/SeayInsights/dream-studio/main/core/ghost.py",
            ["core/ghost.py"],
        ),
        (
            "github.com/SeayInsights/dream-studio/blob/main/core/ghost.py",
            ["core/ghost.py"],
        ),
        (
            "https://github.com/seayinsights/Dream-Studio/blob/main/core/ghost.py",
            ["core/ghost.py"],
        ),
        (
            "https://github.com/SeayInsights/dream-studio/blob/feat/x/core/ghost.py",
            ["core/ghost.py"],
        ),
        (
            "https://github.com/SeayInsights/dream-studio/blob/main/core/ghost",
            ["core/ghost"],
        ),
        ("file:///C:/work/dream-studio/core/ghost.py", ["core/ghost.py"]),
        ("file:///home/Example/dream-studio/core/ghost.py", ["core/ghost.py"]),
        # several on a line
        ("core/ghost.py and scripts/ghost.py", ["core/ghost.py", "scripts/ghost.py"]),
        ("core/real.py but core/ghost.py", ["core/ghost.py"]),
        ("core/rust/target/x.py", ["core/rust/target/x.py"]),
        # an example ends where its clause ends
        ("e.g. core/new.py; but core/ghost.py is gone", ["core/ghost.py"]),
        ("e.g. core/new.py. Then core/ghost.py is gone", ["core/ghost.py"]),
        ("core/ghost.py is gone, e.g. core/new.py", ["core/ghost.py"]),
        ("for example core/new.py; core/ghost.py", ["core/ghost.py"]),
    ],
)
def test_every_way_a_dead_path_is_written_is_refused(text, expected):
    assert _dead(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "**core/real.py**",
        "*core/real.py*",
        "_core/real.py_",
        "__core/real.py__",
        "~~core/real.py~~",
        "<core/real.py>",
        "<code>core/real.py</code>",
        "A[core/real.py]",
        "A-->core/real.py",
        "core/real.py[0]",
        "core/real.py:27",
        "see core/real.py.",
        "see core/real.py-",
        "see ../core/real.py and /core/real.py and C:\\repo\\core\\real.py",
        "$REPO/core/real.py and <repo>/core/real.py and dream-studio/core/real.py",
        "core\\real.py",
        "core/event_store/{a,b}.py",
        "core/gh[ab]ost.py[0]",
        "core/{pkg/{mod,__init__},real}.py",
        "core/real.py,core/pkg/mod.py",
        "core/*/mod.py",
        "core/**/mod.py",
        "core/**",
        "core/p*",
        "core/pkg/m*d.py",
        "core/pkg/mod.p*",
        "core/a.b*",
        "core/pkg/mo*d and core/pkg/modXpy*",
        "core/pkg/*",
        "core/pkg/",
        "core/pkg/mod.connect",
        "core/pkg/mod.aconnect and core/pkg/mod.Thing and core/pkg/mod.method",
        "core/pkg/mod.CONST and core/pkg/mod.TYPED",
        "`core/pkg/mod.connect`",
        "core/$NAME/mod.py and core/${NAME}/mod.py and core/<name>/mod.py",
        "core/event\\_store/a.py",
        "a glob core/event_store/*.py",
        "migrations `core/event_store/[ab].py` and `core/event_store/0[3-9][0-9]_x.py`",
        "rust/ds-x/tools/y.py",
        "core/data.json",
        # prose, an example, generated state, a placeholder file, another repository
        "the core/runtime layer and core/new words, in tools/ and so on",
        "core/ghost.123 and core/v1.2",
        "for example core/new_module.py, or e.g. scripts/other.py",
        "E.g. core/new.py and For Example core/new2.py and for instance core/new3.py",
        "e.g. core/new.py, core/new2.py and e.g. scripts/new3.py; done",
        "`core/__pycache__/real.cpython-312.pyc`",
        "`core/pkg/.gitkeep` keeps the directory",
        "see ../dream-studio-enterprise/core/ghost.py",
        "https://example.com/org/repo/blob/main/core/ghost.py",
        "https://github.com/SeayInsights/dream-agent-skills/blob/main/core/ghost.py",
        "git+https://github.com/org/repo.git#subdirectory=core/ghost.py",
        "https://github.com/SeayInsights/dream-studio.git#subdirectory=core/ghost.py",
        "https://github.com/SeayInsights/dream-studio/blob/main/docs/x.md",
        "https://github.com/SeayInsights/dream-studio/blob/main/core/real.py",
        "file:///home/Example/elsewhere/core/ghost.py",
        "the MCP methods tools/list and `tools/call`, built to rust/target/release/ds-rs",
        "built to `rust/target/release/ds-rs`",
        "~/.dream-studio/core/ghost.py and /home/Example/core/ghost.py",
    ],
)
def test_what_is_in_the_tree_or_is_not_a_claim_is_not_refused(text):
    assert _dead(text) == []


def test_a_bare_word_is_read_when_it_is_code_and_not_when_it_is_prose():
    assert _dead("the core/runtime layer") == []
    assert _dead("`core/runtime`") == ["core/runtime"]
    assert _dead("<code>core/runtime</code>") == ["core/runtime"]
    assert _dead("```text\ncore/runtime\n```\n") == ["core/runtime"]
    assert _dead("core/runtime", markdown=False) == ["core/runtime"]
    assert _dead("we ship scripts/ and tools/ here") == []
    assert _dead("```text\n  scripts/, tools/   maintenance\n```") == ["tools/"]


def test_a_file_that_is_not_markdown_has_no_fences_and_is_all_code():
    assert _dead("```\ncore/runtime\n```", markdown=False) == ["core/runtime"]
    assert _dead("core/runtime\n```\ncore/ghost\n```\ncore/ghost2", markdown=False) == [
        "core/runtime",
        "core/ghost",
        "core/ghost2",
    ]


def test_a_fence_hides_nothing_and_ends_with_its_own_kind_of_marker():
    assert _dead("```\ncore/ghost.py\n```\ncore/other.py\n") == ["core/ghost.py", "core/other.py"]
    # prose again after the fence closes
    assert _dead("```\n```\ncore/runtime\n") == []
    assert _dead("~~~\ncore/runtime\n~~~\ncore/runtime\n") == ["core/runtime"]
    # a different marker inside does not close it, and a shorter one does not close a longer one
    assert _dead("```\n~~~\ncore/runtime\n```\ncore/runtime\n") == ["core/runtime"]
    assert _dead("````\n```\ncore/runtime\n````\ncore/runtime\n") == ["core/runtime"]
    # a fence that never ends is code to the end of the document
    assert _dead("```\ncore/a\ncore/b\n") == ["core/a", "core/b"]
    assert _dead("~~~\ncore/a\n") == ["core/a"]


def test_a_url_is_read_only_when_it_is_this_repositorys():
    assert _dead("https://example.com/core/ghost.py") == []
    assert _dead(
        "see https://github.com/SeayInsights/dream-studio/blob/main/core/ghost.py now"
    ) == ["core/ghost.py"]
    assert _dead("xgithub.com/SeayInsights/dream-studio/blob/main/core/ghost.py") == []


# ---------------------------------------------------------------------------------------------
# Examples, and where an example stops.
# ---------------------------------------------------------------------------------------------


def test_an_example_is_the_clause_it_is_in():
    assert _dead("e.g. core/ghost.py") == []
    assert _dead("(e.g. core/ghost.py)") == []
    assert _dead("e.g. core/a.py, core/b.py and core/c.py") == []
    assert _dead("e.g. core/a.py; core/ghost.py") == ["core/ghost.py"]
    assert _dead("e.g. core/a.py. core/ghost.py") == ["core/ghost.py"]
    assert _dead("e.g. core/a.py.") == []
    # each marker opens its own range, and ranges that touch are one
    assert _dead("e.g. core/a.py; for example core/b.py; core/ghost.py") == ["core/ghost.py"]
    assert _dead("for example core/a.py e.g. core/b.py") == []
    assert _dead("core/ghost.py then e.g. core/a.py") == ["core/ghost.py"]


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
        "<!-- note 2026-01-01 core/gone.py -->",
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
        "<!-- reviewer note: core/ghost.py -->",
        "<!-- Last reviewed, core/ghost.py -->",
        "<!-- Reviewed: core/ghost.py -->",
        "<!--\ncore/ghost.py\n-->",
        # the date is not on the first line, or not near its start
        "<!-- review\n2026-01-01 core/ghost.py -->",
        "<!-- " + "x" * DATE_WINDOW + " 2026-01-01 core/ghost.py -->",
    ],
)
def test_any_other_comment_is_read_like_text(comment):
    assert _dead(comment) == ["core/ghost.py"]


def test_the_date_may_sit_anywhere_in_the_window_of_the_first_line():
    inside = "<!-- " + "x" * (DATE_WINDOW - 20) + " 2026-01-01 core/gone.py -->"
    assert _dead(inside) == []
    assert _dead("<!-- 2026-01-01 -->\ncore/ghost.py") == ["core/ghost.py"]
    assert _dead("<!-- 20260101 core/ghost.py -->") == ["core/ghost.py"]
    assert _dead("<!-- 2026-1-01 core/ghost.py -->") == ["core/ghost.py"]
    assert _dead("<!-- v2026-01-01x core/ghost.py -->") == ["core/ghost.py"]


def test_a_comment_may_run_forty_lines_and_no_more():
    body = "<!-- Last reviewed 2026-01-01\n" + "filler\n" * (COMMENT_LINES - 1)
    assert body.count("\n") == COMMENT_LINES
    assert _dead(body + "core/gone.py -->") == []
    over = "<!-- Last reviewed 2026-01-01\n" + "filler\n" * COMMENT_LINES
    assert over.count("\n") == COMMENT_LINES + 1
    assert _dead(over + "core/gone.py -->") == ["core/gone.py"]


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
    # An opener inside a comment that is history is part of it; one before it is read as text.
    assert _dead("<!-- a stray <!-- 2026-01-01 core/gone.py -->") == []
    assert _dead("<!-- stray core/ghost.py <!-- 2026-01-01 core/gone.py -->\ncore/g2.py") == [
        "core/ghost.py",
        "core/g2.py",
    ]
    # The close must come after the opener's own `<!--`: `<!-->` is not a comment.
    assert _dead("<!--> core/ghost.py -->") == ["core/ghost.py"]


# ---------------------------------------------------------------------------------------------
# The glob matcher, the brace expander and the limits.
# ---------------------------------------------------------------------------------------------


def test_a_glob_matches_files_and_directories_one_segment_at_a_time():
    for pattern in [
        "core/*/b.py",
        "core/**/b.py",
        "core/**/mod.py",
        "core/**",
        "core/pkg/m*",
        "core/pkg/*d.py",
        "core/pkg/m*d.py",
        "core/p*",
        "core/*",
        "*/real.py",
        "core/a.b*",
        "core/*/*",
        "**/mod.py",
        "core/**/**/mod.py",
    ]:
        assert _TREE.matches(pattern), pattern
    for pattern in [
        "core/*/ghost.py",
        "core/*.py/x",
        "core/pkg/mo",
        "core/pkg/mo*d",
        "core/pkg/mod.p",
        "core/pkg/modXpy*",
        "core/*/*/*",
        "core/**/ghost.py",
        "core/a*b.py2",
        "core/ghost*",
        "ghost/*",
        "core/pkg/mod.py/*",
    ]:
        assert not _TREE.matches(pattern), pattern


def test_a_star_stays_inside_one_segment_and_a_dot_is_a_dot():
    tree = Tree.of(["core/a/b/c.py", "core/aXb.py", "core/a.b.py"])
    assert tree.matches("core/a*b.py")
    assert tree.matches("core/a.b.py") and not tree.matches("core/aXb.p")
    assert tree.matches("core/a/*/c.py") and not tree.matches("core/*/c.py")
    assert tree.matches("core/a.*") and not tree.matches("core/aY*")
    assert tree.matches("core/a/**/c.py") and tree.matches("core/**/c.py")
    assert not tree.matches("core/a/c.py")


def test_brace_expansion_nests_and_gives_up_when_it_would_explode():
    assert _expand_braces("a") == ["a"]
    assert _expand_braces("{a,b}") == ["a", "b"]
    assert _expand_braces("x{a,b}y") == ["xay", "xby"]
    assert _expand_braces("{a,b}{c,d}") == ["ac", "ad", "bc", "bd"]
    assert _expand_braces("{a,{b,c}}") == ["a", "b", "c"]
    assert _expand_braces("x{a,b{c,d}}y") == ["xay", "xbcy", "xbdy"]
    assert _expand_braces("{a}") == ["a"]
    assert _expand_braces("{}") == [""]
    # unbalanced is left as written, and a stray brace or comma outside any group is literal
    assert _expand_braces("{a,b") == ["{a,b"]
    assert _expand_braces("a,b}") == ["a,b}"]
    assert _expand_braces("}{") == ["}{"]
    # at the limit it expands; one over, it refuses
    assert len(_expand_braces("{a,b}" * 8)) == MAX_EXPANSIONS
    with pytest.raises(_TooComplex):
        _expand_braces("{a,b}" * 9)
    with pytest.raises(_TooComplex):
        _expand_braces("{" + ",".join(["a"] * (MAX_EXPANSIONS + 1)) + "}")
    assert len(_expand_braces("{" + ",".join(["a"] * MAX_EXPANSIONS) + "}")) == MAX_EXPANSIONS


def test_a_token_at_the_size_limits_is_checked_and_one_over_is_reported():
    exact = "`core/" + "a" * (MAX_RUN - len("core/")) + "`"
    assert _dead(exact) == ["core/" + "a" * (MAX_RUN - len("core/"))]
    over = "`core/" + "a" * (MAX_RUN - len("core/") + 1) + "`"
    assert [t.split(" ")[0] for t in _dead(over)] == [TOO_COMPLEX.split(" ")[0]]
    assert _dead("core/" + "{a,b}" * 8 + ".md") != []
    assert [t[: len(TOO_COMPLEX)] for t in _dead("core/" + "{a,b}" * 9 + ".md")] == [TOO_COMPLEX]
    fits = "core/*" + "a" * (MAX_SEGMENT - 1)
    assert _dead(f"`{fits}`") == [fits]
    too_long = "core/*" + "a" * MAX_SEGMENT
    assert [t[: len(TOO_COMPLEX)] for t in _dead(f"`{too_long}`")] == [TOO_COMPLEX]
    # a long run that is not a path is not a finding
    assert _dead("x" * (MAX_RUN * 3)) == []
    assert _dead("a/" + "x" * (MAX_RUN * 3)) == []
    assert _dead("C:/" + "x" * (MAX_RUN * 3) + "/core/ghost.py") != []  # a drive path may be a path


# ---------------------------------------------------------------------------------------------
# Time: a gate that hangs is a defect. Each shape is a megabyte on one line or many.
# ---------------------------------------------------------------------------------------------

_MB = 1024 * 1024


def test_many_unclosed_comment_openers_are_linear():
    assert _timed("<!-- " * (_MB // 5)) == []
    assert _timed("<!-- a " * (_MB // 7) + "-->") == []
    assert _timed("<!-- 2026-01-01 core/ghost.py " * 5000 + "-->")[:1] == []
    assert _timed("<!-- 2026-01-01 core/gone.py -->\n" * (_MB // 34)) == []
    assert _timed("<!-- a -->\n" * (_MB // 11)) == []


def test_many_brackets_after_a_path_are_linear():
    found = _timed("core/x.py" + "[" * _MB)
    assert [t[: len(TOO_COMPLEX)] for _, t in found] == [TOO_COMPLEX]
    found = _timed("core/" + "[a" * (_MB // 2))
    assert [t[: len(TOO_COMPLEX)] for _, t in found] == [TOO_COMPLEX]
    assert _timed("[a" * (_MB // 2)) == []
    assert _timed("core/real.py " + "[a " * (_MB // 3)) == []


def test_many_code_spans_and_many_tokens_on_one_line_are_linear():
    found = _timed("`a` core/ghost.py " * (_MB // 18))
    assert len(found) == _MB // 18
    assert _timed("`a` " * (_MB // 4) + "core/real.py") == []
    assert _timed("`" * _MB) == []
    assert _timed("<code>a</code> core/real.py " * (_MB // 28)) == []
    assert _timed("<code>" * (_MB // 6) + "core/real.py") == []


def test_brace_groups_that_would_multiply_are_refused_quickly():
    found = _timed("core/" + "{a,b}" * 20)
    assert [t[: len(TOO_COMPLEX)] for _, t in found] == [TOO_COMPLEX]
    found = _timed("core/" + "{" * 500_000)
    assert [t[: len(TOO_COMPLEX)] for _, t in found] == [TOO_COMPLEX]
    assert _timed("{" * 500_000 + " core/real.py") == []
    began = time.perf_counter()
    assert _expand_braces("{" * 500_000) == ["{" * 500_000]
    assert _expand_braces("{" * 200_000 + "a" + "}" * 200_000) == ["a"]
    assert _expand_braces("{a," * 100_000 + "}") == ["{a," * 100_000 + "}"]
    assert time.perf_counter() - began < 5


def test_many_globs_and_hostile_globs_are_bounded_by_the_tree():
    found = _timed(" ".join(f"core/x{i}*/y.py" for i in range(_MB // 20)))
    assert len(found) == _MB // 20
    assert _timed("core/" + "*a" * 100 + "b.py")[0][1].startswith("core/")
    assert _timed("`core/" + "**/" * 600 + "x.py`")[0][1].startswith("core/")
    assert _timed("core/" + "a*" * 120 + ".py")[0][1].startswith("core/")
    # `**` and `*` alternating: every route reaches the same (segment, node) pairs
    assert _timed("`core/" + "**/*/" * 300 + "x.py`")[0][1].startswith("core/")
    assert _timed("`core/" + "*/**/" * 300 + "x.py`")[0][1].startswith("core/")


def test_many_lines_and_many_markers_and_prefixes_are_linear():
    assert len(_timed("core/ghost.py\n" * (_MB // 14))) == _MB // 14
    assert _timed("e.g. core/real.py " * (_MB // 18)) == []
    assert [t[: len(TOO_COMPLEX)] for _, t in _timed("./" * (_MB // 2) + "core/real.py")] == [
        TOO_COMPLEX
    ]
    assert _timed("core/" + "./" * (_MB // 2)) != []
    assert _timed("<a>" * (_MB // 3)) == []
    assert _timed("```\n" * (_MB // 4)) == []
    assert _timed("A-->core/real.py " * (_MB // 17)) == []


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


# ---------------------------------------------------------------------------------------------
# Boundaries and forms a mutation sweep found unpinned.
# ---------------------------------------------------------------------------------------------


def test_the_limits_are_the_ones_the_docstring_states():
    stated = {
        "256 expansions": MAX_EXPANSIONS,
        "2048 characters": MAX_RUN,
        "255": MAX_SEGMENT,
        "300 characters": DATE_WINDOW,
        "40 lines": COMMENT_LINES,
    }
    for phrase, value in stated.items():
        assert phrase in __doc__ and phrase.split()[0] == str(value), phrase


def test_a_review_date_counts_only_inside_the_window_and_inside_the_comment():
    inside = "<!--" + " " * (DATE_WINDOW - len("2026-01-01")) + "2026-01-01 core/gone.py -->"
    assert _dead(inside) == []
    assert _dead(inside.replace("<!--", "<!-- ")) == ["core/gone.py"]
    # a date after the close, a month with no day, and a close that is part of the opener
    assert _dead("<!-- core/ghost.py --> 2026-01-01 core/other.py") == [
        "core/ghost.py",
        "core/other.py",
    ]
    assert _dead("<!-- reviewed 2026-01 core/ghost.py -->") == ["core/ghost.py"]
    assert _dead("<!--> 2026-01-01 core/gone.py -->") == []


@pytest.mark.parametrize(
    "marker", ["e.g.", "E.G.", "for example", "For Example", "for instance", "FOR INSTANCE"]
)
def test_each_example_marker_excuses_its_own_clause_and_only_that(marker):
    assert _dead(f"{marker} core/ghost.py") == []
    assert _dead(f"{marker} core/ghost.py; core/ghost2.py") == ["core/ghost2.py"]
    assert _dead(f"{marker}`core/ghost.py`") == []
    assert _dead(f"{marker} core/ghost.py. core/ghost2.py") == ["core/ghost2.py"]


def test_a_word_ending_in_eg_is_not_an_example_marker():
    assert _dead("sae.g. core/ghost.py") == ["core/ghost.py"]


def test_a_fence_is_closed_by_its_own_kind_and_a_fence_line_is_not_text():
    assert _dead("```\n~~~\ncore/runtime\n```") == ["core/runtime"]
    assert _dead("``\nthe core/runtime layer") == []
    assert _dead("```core/ghost.py\n```") == []
    assert _dead("```\nx\n```core/ghost.py") == []
    assert _dead("```core/ghost.py", markdown=False) == ["core/ghost.py"]


def test_html_tags_and_code_spans_are_read_in_any_case():
    assert _dead("<CODE>core/runtime</CODE>") == ["core/runtime"]
    assert _dead("<B>core/ghost.py</B>") == ["core/ghost.py"]


def test_allowances_match_by_token_and_by_path_segment():
    assert _dead("`tools/list/`") == []
    assert _dead("`core/pkg/__pycache__/x.cpython-312.pyc`") == []
    assert _dead("`tools` and `core/real.py`") == []
    assert _dead("the core/gate.py-style check") == []


def test_a_path_after_an_angle_bracket_and_after_a_comma_is_read():
    assert _dead("a<core/ghost.py>") == ["core/ghost.py"]
    assert _dead("core/real.py,$REPO/core/ghost.py") == ["core/ghost.py"]
    assert _dead("core/real.py},core/ghost.py")[-1] == "core/ghost.py"
    assert _dead("`c:/repo/core/ghost.py`") == ["core/ghost.py"]


def test_wrappers_are_peeled_four_deep_and_their_closing_marks_with_them():
    assert _dead("**_~~*core/ghost.py*~~_**") == ["core/ghost.py"]
    assert _dead("_**core/ghost.py**_") == ["core/ghost.py"]
    assert _dead("**~~core/ghost.py~~**") == ["core/ghost.py"]
    assert _dead("**core/pkg/__init__**") == []


@pytest.mark.parametrize(
    "written",
    ["gh[ab]*", "gh[ab].py", "gh[ab]/x", "gh[ab][cd]", "gh[ab]-x", "g[0]:[cd]x", "gh[ab"],
)
def test_a_character_class_checks_the_directory_before_it(written):
    expected = ["core/nodir/gh"] if written == "gh[ab" else ["core/nodir/"]
    assert _dead(f"`core/nodir/{written}`") == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/SeayInsights/dream-studio/blob/core/core/ghost.py",
        "https://github.com/SeayInsights/dream-studio/tree/core/core/ghost.py",
        "https://github.com/SeayInsights/dream-studio/raw/core/core/ghost.py",
        "https://raw.githubusercontent.com/SeayInsights/dream-studio/core/core/ghost.py",
        "https://RAW.GITHUBUSERCONTENT.COM/seayinsights/dream-studio/core/core/ghost.py",
        "https://github.com/SeayInsights/dream-studio.git/blob/core/core/ghost.py",
        "https://github.com/SeayInsights/dream-studio/blob/core/core/ghost.py#L10",
        "https://github.com/SeayInsights/dream-studio/blob/core/core/ghost.py?plain=1",
        "github.com/SeayInsights/dream-studio/core/ghost.py",
    ],
)
def test_an_url_of_this_repository_names_the_path_after_its_ref(url):
    # the ref is skipped even when it is itself the name of a top-level directory
    assert _dead(url) == ["core/ghost.py"]


def test_an_url_path_starts_at_the_first_top_level_name_known_to_the_tree():
    base = "https://github.com/SeayInsights/dream-studio/blob/main/"
    assert _dead(base + "tools/ghost.py") == ["tools/ghost.py"]
    assert _dead(base + "docs/gone.md") == []  # not a path the guard reads
    assert _dead(base + "core/a/core/b.py") == ["core/a/core/b.py"]


def test_a_file_url_names_the_path_below_the_repository_directory():
    assert _dead("FILE:///home/Example/dream-studio-v2/core/ghost.py") == ["core/ghost.py"]
    assert _dead("file:///C:/work/core/ghost.py") == ["core/ghost.py"]


def test_a_tree_with_no_reader_defines_nothing_and_a_dotted_directory_is_not_a_function():
    bare = Tree.of(["core/a.py"])
    assert not bare.defines("core/a.py", "x")
    assert [t for _, t in dead_paths("`core/a.connect`", bare)] == ["core/a.connect"]
    dotted = Tree.of(["core/v.x/mod.py"], read=lambda path: "def connect():\n    pass\n")
    assert dead_paths("`core/v.x/mod.connect`", dotted) == []
    assert dead_paths("`core/v.x/mod.ghost`", dotted) != []


def test_a_data_file_is_code_and_a_module_with_a_bad_byte_is_still_read(tmp_path):
    repo = _git_repo(
        tmp_path,
        {
            "docs/a.yaml": "path: core/runtime\n",
            "docs/b.md": "the core/runtime layer\n",
            "docs/c.md": "`core/pkg/mod.connect`\n",
            "core/pkg/mod.py": b"# \xff\ndef connect():\n    pass\n",
        },
    )
    assert dead_paths_in_repo(repo, historical={}) == {"docs/a.yaml": [(1, "core/runtime")]}


def test_a_glob_is_walked_once(monkeypatch):
    tree = Tree.of(["core/a.py"])
    calls = []
    real = tree._walk
    monkeypatch.setattr(tree, "_walk", lambda pattern: calls.append(pattern) or real(pattern))
    assert tree.matches("core/*.py") and tree.matches("core/*.py")
    assert calls == ["core/*.py"]


def test_a_double_star_crosses_levels_and_a_hostile_glob_on_a_deep_tree_is_bounded():
    deep = Tree.of(["core/" + "/".join(f"d{i}" for i in range(14)) + "/x.py"])
    assert deep.matches("core/**/x.py") and deep.matches("core/**/d13/x.py")
    assert deep.matches("core/" + "**/" * 600 + "x.py")
    assert not deep.matches("core/*/x.py")
    began = time.perf_counter()
    for pattern in [
        "core/" + "**/*/" * 300 + "zzz.py",
        "core/" + "*/**/" * 300 + "zzz.py",
        "core/" + "**/" * 600 + "zzz.py",
    ]:
        assert not deep.matches(pattern)
    assert time.perf_counter() - began < 5


def test_a_trailing_star_matches_an_empty_tail():
    assert _TREE.matches("core/pkg/mod.py*") and _TREE.matches("core/pkg/mod.py**")


def test_boundaries_the_second_sweep_found_unpinned():
    assert _dead("````\n```\ncore/runtime\n````") == ["core/runtime"]  # a short fence is no close
    assert _dead("  ```\ncore/runtime\n  ```") == ["core/runtime"]  # an indented fence is one
    assert _dead("~/core/ghost.py") == []  # the operator's home, not this repository
    assert _dead("`core/pkg/mod.conn`") == ["core/pkg/mod.conn"]  # `def connect` is not `conn`
