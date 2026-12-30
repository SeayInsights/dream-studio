"""Which Rust files run Python, derived from the Rust sources (work order PYRM-0).

A Rust file runs Python in one of two ways. It names an interpreter itself (``DS_PYTHON`` or
``Command::new("py")``), or it calls a helper that does: ``common::usable_python`` in a test crate,
``ds_golden::golden`` and ``ds_golden::Python`` for the parity tests. The first kind is a text match.
The second kind cannot be listed by hand: a helper is added the day a test needs it. So the helpers
are *found* in the sources, never named here:

1. A *spawner* is an item (a function, or the type of an ``impl`` block) whose body names an
   interpreter.
2. An item whose body calls a spawner, or mentions a spawner type, is a spawner too, until nothing new
   is found (``golden`` runs ``Python::locate`` in check mode, ``usable_python`` calls the private
   ``python``).
3. A public spawner is visible to the files that can name it: the tests of its crate when it sits in
   ``tests/common``, any file that names the crate when it sits in ``src``.
4. A file that calls a visible spawner runs Python, and the spawners it calls are its ``via``.

Comments are blanked before anything is matched, and string contents are blanked before braces are
counted, so a ``{`` inside a literal cannot move an item's end.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import NamedTuple

#: What an interpreter looks like once the quotes are off a literal: ``py``, ``python``, ``python3.12``,
#: ``python.exe``, or a path that ends in one (``C:\\Python312\\python.exe``, ``/usr/bin/python3``).
_PYNAME = re.compile(r"(?:.*[\\/])?(?:py|python[\d.]*)(?:\.exe)?", re.IGNORECASE)
#: A literal that is a whole command line (``"python3 -c 1"``, ``"py -3 x.py"``) or a format string for an
#: interpreter name (``"python{}"``); a sentence that merely contains the word does not match.
_COMMAND_LITERAL = re.compile(
    r"(?:py|python[\d.]*)(?:\.exe)?\s+(?:-\S|\S+\.py\b)|python[\d.]*\{", re.IGNORECASE
)
#: The function a literal is the first argument of must be one that runs or builds a command.
_COMMANDISH = re.compile(
    r"command|cmd|arg|spawn|run|exec|output|status|which|call|invoke|python|py|interpreter|shell",
    re.IGNORECASE,
)
_CALL_BEFORE = re.compile(r"([A-Za-z_][\w:]*)\s*\(\s*$")
_ARRAY_NEXT = re.compile(r'\s*,\s*"(?:-[^"]*|[^"]*\.py)"')
_DS_PYTHON = re.compile(r"\bDS_PYTHON\b")

_ITEM = re.compile(
    r"\b(?P<kind>fn|struct|enum|impl|trait)\b(?P<rest>[^{;]*)(?P<end>[{;])",
)
_MOD_COMMON = re.compile(r"\bmod\s+common\b")
_PUB = re.compile(r"\bpub\b(?:\([^)]*\))?\s*(?:(?:async|const|unsafe|extern)\s+)*$")


class Item(NamedTuple):
    kind: str
    name: str
    public: bool
    start: int
    end: int
    owner: str  # the impl type a method sits in, or ""


def mask(text: str) -> tuple[str, str]:
    """``(without_comments, without_comments_and_strings)``, both the length of ``text``.

    Comments become spaces; in the second string, the inside of string and char literals does too.
    """
    keep, bare, _lits = scan(text)
    return keep, bare


def scan(text: str) -> tuple[str, str, list[tuple[int, int]]]:
    """``mask`` and the ``(start, end)`` of every string literal, raw strings and byte strings included
    (a literal's quotes are part of it; a comment holds none)."""
    keep: list[str] = []
    bare: list[str] = []
    lits: list[tuple[int, int]] = []
    i, n = 0, len(text)

    def put(chunk: str, literal: bool) -> None:
        if literal and chunk[0] != "'":  # ``i`` is where the chunk starts: nothing is skipped
            lits.append((i, i + len(chunk)))
        keep.append(chunk)
        bare.append(re.sub(r"[^\n]", " ", chunk) if literal else chunk)

    def blank(chunk: str) -> None:
        both = re.sub(r"[^\n]", " ", chunk)
        keep.append(both)
        bare.append(both)

    while i < n:
        ch = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(text[i:j])
            i = j
        elif text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            blank(text[i:j])
            i = j
        elif ch in "rb" and re.match(r'b?r#*"', text[i : i + 12]):
            m = re.match(r'b?r(#*)"', text[i : i + 12])
            assert m
            close = '"' + m.group(1)
            j = text.find(close, i + m.end())
            j = n if j < 0 else j + len(close)
            put(text[i:j], True)
            i = j
        elif ch == '"' or (ch == "b" and text.startswith('b"', i)):
            j = i + (2 if ch == "b" else 1)
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            put(text[i:j], True)
            i = j
        elif ch == "'" and re.match(r"'(?:\\.[^']*|[^\\'])'", text[i : i + 12]):
            m = re.match(r"'(?:\\.[^']*|[^\\'])'", text[i : i + 12])
            assert m
            put(m.group(0), True)
            i += m.end()
        else:
            put(ch, False)
            i += 1
    return "".join(keep), "".join(bare), lits


def literal_text(chunk: str) -> str:
    """What a literal says: the quotes, the ``b``/``r``/``#`` prefix and suffix off."""
    m = re.match(r'b?r?(#*)"(.*)"\1$', chunk, re.DOTALL)
    return m.group(2) if m else chunk


def interpreters(
    keep: str, bare: str, lits: list[tuple[int, int]], lo: int = 0, hi: int | None = None
) -> list[str]:
    """``"DS_PYTHON"`` and ``"interpreter"``, once per place in ``keep[lo:hi]`` that names a Python
    interpreter in code: ``DS_PYTHON`` as a name or as a whole literal (``env::var("DS_PYTHON")``, not a
    message that mentions it); an interpreter name as the first argument of a function that builds or
    runs a command (``Command::new("py")``, ``Command::new("python3.12")``, ``hermetic::command("py")``,
    an absolute path to ``python.exe``); an array that starts like an argv (``["python", "-m", ...]``); a
    literal that is a whole command line (``"python3 -c 1"``) or a format string (``"python{}"``). A
    string that only contains one of these, a comparison with a language name (``== "python"``), an
    arm of a language table (``=> "python"``) and a comment do not count."""
    end = len(keep) if hi is None else hi
    out: list[str] = []
    for m in _DS_PYTHON.finditer(bare, lo, end):
        out.append("DS_PYTHON")
    for start, stop in lits:
        if start < lo or stop > end or not keep[start:stop].strip():
            continue
        body = literal_text(keep[start:stop])
        if body == "DS_PYTHON":
            out.append("DS_PYTHON")
            continue
        if _COMMAND_LITERAL.fullmatch(body.strip()) or _COMMAND_LITERAL.match(body):
            out.append("interpreter")
            continue
        if not _PYNAME.fullmatch(body):
            continue
        before = bare[:start].rstrip()
        if before.endswith("("):
            call = _CALL_BEFORE.search(before)
            name = call.group(1) if call else ""
            # ``Command::new("py")`` yes, ``Scenario::new("py", ...)`` no: ``new`` alone says nothing.
            if name.endswith("Command::new") or (
                name.rpartition("::")[2] != "new" and _COMMANDISH.search(name.rpartition("::")[2])
            ):
                out.append("interpreter")
        elif before.endswith("[") and _ARRAY_NEXT.match(keep, stop):
            out.append("interpreter")
    return out


def _close(bare: str, open_at: int) -> int:
    depth = 0
    for j in range(open_at, len(bare)):
        if bare[j] == "{":
            depth += 1
        elif bare[j] == "}":
            depth -= 1
            if depth == 0:
                return j + 1
    return len(bare)


def items(bare: str) -> list[Item]:
    """The functions and the types with an ``impl`` block of one masked file, with their extents."""
    found: list[Item] = []
    for m in _ITEM.finditer(bare):
        kind, rest = m.group("kind"), m.group("rest")
        name_match = re.match(r"\s+([A-Za-z_]\w*)", rest)
        if kind == "impl":
            header = rest.split(" for ", 1)[-1] if " for " in rest else rest
            header = re.sub(r"<[^<>]*>", "", header)
            ids = re.findall(r"[A-Za-z_]\w*", header.split(" where ", 1)[0])
            ids = [i for i in ids if i not in ("dyn", "mut", "const")]
            if not ids:
                continue
            name = ids[-1]
        elif name_match:
            name = name_match.group(1)
        else:
            continue
        before = bare[max(0, m.start() - 40) : m.start()]
        public = bool(_PUB.search(before))
        end = _close(bare, m.end() - 1) if m.group("end") == "{" else m.end()
        found.append(Item(kind, name, public, m.start(), end, ""))
    impls = [i for i in found if i.kind == "impl"]
    out = []
    for it in found:
        owner = ""
        if it.kind == "fn":
            for im in impls:
                if im.start < it.start < im.end:
                    owner = im.name
        out.append(it._replace(owner=owner))
    return out


class Parsed(NamedTuple):
    path: str
    keep: str
    bare: str
    items: list[Item]
    production: str  # ``bare`` without the ``#[cfg(test)]`` modules of the file
    words: frozenset[str]  # every identifier of ``bare``, to reject a name before a regex runs
    lits: list[tuple[int, int]] = []  # the string literals of the file


_CFG_TEST_MOD = re.compile(r"#\[cfg\(test\)\]\s*(?:pub\s+)?mod\s+\w+\s*\{")


def _without_test_modules(bare: str) -> str:
    out = bare
    for m in _CFG_TEST_MOD.finditer(bare):
        end = _close(bare, m.end() - 1)
        out = out[: m.start()] + re.sub(r"[^\n]", " ", bare[m.start() : end]) + out[end:]
    return out


def parse(path: str, text: str) -> Parsed:
    keep, bare, lits = scan(text)
    return Parsed(
        path,
        keep,
        bare,
        items(bare),
        _without_test_modules(bare),
        frozenset(re.findall(r"[A-Za-z_]\w*", bare)),
        lits,
    )


def names_interpreter(text: str) -> bool:
    """Whether ``text`` names an interpreter outside its comments (one file, no helpers considered)."""
    keep, bare, lits = scan(text)
    return bool(interpreters(keep, bare, lits))


def crate_of(path: str) -> str:
    parts = PurePosixPath(path).parts
    return parts[1] if len(parts) > 1 and parts[0] == "rust" else ""


def _crate_ident(crate: str) -> str:
    return crate.replace("-", "_")


def _is_tests_file(path: str) -> bool:
    return "tests" in PurePosixPath(path).parts


def harness_crates(files: dict[str, Parsed]) -> set[str]:
    """Crates that only tests use: no ``src`` file of another crate names them. Their public items are
    test support (``ds-golden``), unlike the production crates whose own code a parity test merely
    calls."""
    crates = {crate_of(p) for p in files} - {""}
    used_by_src: set[str] = set()
    for p in files.values():
        if "src" not in PurePosixPath(p.path).parts:
            continue
        for c in crates:
            if c != crate_of(p.path) and re.search(rf"\b{_crate_ident(c)}\b", p.production):
                used_by_src.add(c)
    return crates - used_by_src


def _prefix(definer: Parsed) -> str:
    parts = PurePosixPath(definer.path).parts
    return (
        "common"
        if ("common" in parts and "tests" in parts)
        else _crate_ident(crate_of(definer.path))
    )


def _use_leaves(bare: str) -> set[str]:
    """The names a file's ``use`` declarations bring in (the last component of each path)."""
    names: set[str] = set()
    for m in re.finditer(r"\buse\s+([^;]+);", bare):
        names.update(re.findall(r"\b([A-Za-z_]\w*)\b(?!\s*::)", m.group(1)))
    return names


def _binds(
    user: Parsed, definer: Parsed, kind: str, name: str, span: tuple[int, int] | None
) -> bool:
    """Whether ``user`` (optionally only its ``span``) calls the function, or names the type, that
    ``definer`` defines."""
    bare = user.bare if span is None else user.bare[span[0] : span[1]]
    n = re.escape(name)
    if name not in user.words:
        return False
    if user.path == definer.path:
        return bool(
            re.search(rf"(?<![\w.]){n}\s*\(", bare)
            if kind == "fn"
            else re.search(rf"(?<![\w:]){n}\b", bare)
        )
    prefix = re.escape(_prefix(definer))
    if re.search(rf"\b{prefix}::(?:\w+::)*{n}\b", bare):
        return True
    imported = name in _use_leaves(user.bare) and re.search(
        rf"\buse\s+[^;]*\b{prefix}\b", user.bare
    )
    if not imported:
        return False
    return bool(
        re.search(rf"(?<![\w.:]){n}\s*\(", bare)
        if kind == "fn"
        else re.search(rf"(?<![\w:]){n}\b", bare)
    )


def _visible(definer: Parsed, user: Parsed) -> bool:
    """Whether ``user`` can name a public item of ``definer``."""
    if definer.path == user.path:
        return True
    crate = crate_of(definer.path)
    if not crate:
        return False
    parts = PurePosixPath(definer.path).parts
    if "common" in parts and "tests" in parts:
        sibling = PurePosixPath(user.path)
        # The sibling files of ``tests/common`` (the same directory, so the same crate) that say
        # ``mod common;``.
        return sibling.parent == PurePosixPath(*parts[: parts.index("tests") + 1]) and bool(
            _MOD_COMMON.search(user.bare)
        )
    return crate_of(user.path) == crate or bool(re.search(rf"\b{_crate_ident(crate)}\b", user.bare))


def spawners(files: dict[str, Parsed]) -> dict[tuple[str, str], tuple[str, bool]]:
    """``{(file, item name): (kind, exported)}`` of every item that runs Python, directly or by calling
    another spawner. ``exported`` is a public item of a test-support file (``tests/``) or of a crate
    that only tests use: the helpers a parity test borrows."""
    harness = harness_crates(files)
    found: dict[tuple[str, str], tuple[str, bool]] = {}

    def add(p: Parsed, it: Item) -> bool:
        name = it.owner or it.name
        kind = "type" if (it.kind == "impl" or it.owner) else "fn"
        public = it.public
        if kind == "type":
            public = any(
                x.kind in ("struct", "enum", "trait") and x.name == name and x.public
                for x in p.items
            )
        exported = public and (_is_tests_file(p.path) or crate_of(p.path) in harness)
        key = (p.path, name)
        if key in found and (found[key][1] or not exported):
            return False
        found[key] = (kind, exported)
        return True

    for p in files.values():
        for it in p.items:
            if it.kind in ("fn", "impl") and interpreters(p.keep, p.bare, p.lits, it.start, it.end):
                add(p, it)
    changed = True
    while changed:
        changed = False
        for p in files.values():
            for it in p.items:
                if it.kind not in ("fn", "impl") or (p.path, it.owner or it.name) in found:
                    continue
                if _calls_a_spawner(files, found, p, it):
                    changed = add(p, it) or changed
    return found


def _calls_a_spawner(files: dict[str, Parsed], found: dict, p: Parsed, it: Item) -> bool:
    own = (p.path, it.owner or it.name)
    for (path, name), (kind, exported) in found.items():
        if (path, name) == own or name not in p.words or not (exported or path == p.path):
            continue
        definer = files[path]
        if _visible(definer, p) and _binds(p, definer, kind, name, (it.start, it.end)):
            return True
    return False


class Hit(NamedTuple):
    """How one Rust file runs Python: ``via`` names what it uses, ``production`` says whether that is in
    code that ships (not only in a ``#[cfg(test)]`` module of the file)."""

    via: list[str]
    production: bool


def _evidence(p: Parsed, found: dict, parsed: dict[str, Parsed], keep: str, bare: str) -> set[str]:
    view = p._replace(keep=keep, bare=bare)
    via: set[str] = set()
    via.update(interpreters(keep, bare, p.lits))
    for (dpath, name), (kind, exported) in found.items():
        if dpath == p.path or not exported or name not in p.words:
            continue
        if _visible(parsed[dpath], p) and _binds(view, parsed[dpath], kind, name, None):
            via.add(name)
    return via


def run_python(files: dict[str, str]) -> dict[str, Hit]:
    """``{rust file: Hit}`` for every file of ``files`` (path -> text) that runs Python. ``via`` holds
    ``DS_PYTHON`` or ``interpreter`` for a file that names one, and the helper names for a file that
    calls a spawner."""
    parsed = {path: parse(path, text) for path, text in files.items() if path.endswith(".rs")}
    found = spawners(parsed)
    out: dict[str, Hit] = {}
    for path, p in parsed.items():
        via = _evidence(p, found, parsed, p.keep, p.bare)
        if not via:
            continue
        keep_prod = _blank_test_modules(p.keep, p.bare)
        prod = _evidence(p, found, parsed, keep_prod, p.production)
        out[path] = Hit(sorted(via), bool(prod))
    return out


def _blank_test_modules(keep: str, bare: str) -> str:
    out = keep
    for m in _CFG_TEST_MOD.finditer(bare):
        end = _close(bare, m.end() - 1)
        out = out[: m.start()] + re.sub(r"[^\n]", " ", keep[m.start() : end]) + out[end:]
    return out


def helpers(files: dict[str, str]) -> dict[tuple[str, str], str]:
    """The helpers a parity test borrows, found in ``files``: ``{(file, name): "fn" | "type"}``."""
    parsed = {path: parse(path, text) for path, text in files.items() if path.endswith(".rs")}
    return {k: v[0] for k, v in spawners(parsed).items() if v[1]}
