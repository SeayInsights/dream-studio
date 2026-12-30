"""A syntactic reading of Rust source, for the kernel dependency policy.

``core.gates.kernel_dependencies`` holds some kernel modules to the crates they name and to the
operating-system capabilities they use. Both are questions about what a source file says, so they
need the file with its comments and the text of its string literals taken out, and with its
``use`` declarations expanded. A line-by-line regular expression got three of those wrong: a ``//``
inside a string hid the rest of the line, ``use {sha2};`` and ``extern crate sha2;`` named a crate
without the ``name::`` or ``use name`` shapes the pattern knew, and a block comment was read as code.

This is a lexer and a ``use`` expander, not a Rust parser. It does not see an effect that has no
spelling in the file (a macro that expands to ``std::fs``, ``use std as s;`` followed by ``s::fs``),
so what it proves is *necessary*, not sufficient: the policy says so under ``not_covered``.
"""

from __future__ import annotations

import re
from pathlib import Path

CAPABILITIES = ("fs", "net", "process", "unsafe")

_IDENT_CHAR = re.compile(r"[A-Za-z0-9_]")
_CFG_TEST = re.compile(r"#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]")
_ATTRIBUTE = re.compile(r"\s*#\s*!?\s*\[")
_MOD_DECL = re.compile(r"\s*(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;")
_USE = re.compile(r"\buse\s+([^;]*);")
_EXTERN_CRATE = re.compile(r"\bextern\s+crate\s+([A-Za-z_][A-Za-z0-9_]*)")
_USE_TOKEN = re.compile(r"::|[{},*]|[A-Za-z_][A-Za-z0-9_]*")


def strip_literals(text: str) -> str:
    """``text`` without comments (line and nested block) and with each string or character
    literal reduced to empty quotes, so what is left is code and only code. Newlines are kept."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        two = text[i : i + 2]
        if two == "//":
            while i < n and text[i] != "\n":
                i += 1
        elif two == "/*":
            depth, i = 1, i + 2
            while i < n and depth:
                if text[i : i + 2] == "/*":
                    depth, i = depth + 1, i + 2
                elif text[i : i + 2] == "*/":
                    depth, i = depth - 1, i + 2
                else:
                    if text[i] == "\n":
                        out.append("\n")
                    i += 1
        elif c == "r" and _raw_string_start(text, i):
            hashes = 0
            j = i + 1
            while text[j] == "#":
                hashes, j = hashes + 1, j + 1
            end = text.find('"' + "#" * hashes, j + 1)
            end = n if end < 0 else end + 1 + hashes
            out.append('r""')
            out.extend("\n" for ch in text[i:end] if ch == "\n")
            i = end
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\":
                    i += 1
                if i < n and text[i] == "\n":
                    out.append("\n")
                i += 1
            i += 1
            out.append('""')
        elif c == "'":
            j = _char_literal_end(text, i)
            if j:
                out.append("''")
                i = j
            else:
                out.append(c)  # a lifetime: 'a, 'static
                i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _raw_string_start(text: str, i: int) -> bool:
    """``r"``, ``r#"`` or ``br"``... at ``i``, not the tail of an identifier such as ``bar"``."""
    if i and _IDENT_CHAR.match(text[i - 1]) and text[i - 1] not in "bc":
        return False
    if i > 1 and text[i - 1] in "bc" and _IDENT_CHAR.match(text[i - 2]):
        return False
    j = i + 1
    while j < len(text) and text[j] == "#":
        j += 1
    return j < len(text) and text[j] == '"'


def _char_literal_end(text: str, i: int) -> int:
    """The index after the character literal that opens at ``i``, or 0 when it is a lifetime."""
    if text[i + 1 : i + 2] == "\\":
        j = text.find("'", i + 3)
        return j + 1 if j > 0 else 0
    if text[i + 2 : i + 3] == "'" and text[i + 1 : i + 2] not in ("", "'"):
        return i + 3
    return 0


def _balanced_end(code: str, start: int) -> int:
    """The index after the ``}`` that closes the ``{`` at ``start``."""
    depth = 0
    for j in range(start, len(code)):
        if code[j] == "{":
            depth += 1
        elif code[j] == "}":
            depth -= 1
            if depth == 0:
                return j + 1
    return len(code)


def drop_test_code(code: str) -> tuple[str, set[str]]:
    """``code`` without the items marked ``#[cfg(test)]``, and the names of the modules among
    them that live in a file of their own (``#[cfg(test)] mod tests;``)."""
    out: list[str] = []
    external: set[str] = set()
    pos = 0
    for m in _CFG_TEST.finditer(code):
        if m.start() < pos:
            continue
        out.append(code[pos : m.start()])
        i = m.end()
        while True:  # further attributes on the same item
            a = _ATTRIBUTE.match(code, i)
            if not a:
                break
            close = code.find("]", a.end())
            i = len(code) if close < 0 else close + 1
        decl = _MOD_DECL.match(code, i)
        if decl:
            external.add(decl.group(1))
            pos = decl.end()
            continue
        brace, semi = code.find("{", i), code.find(";", i)
        if brace >= 0 and (semi < 0 or brace < semi):
            pos = _balanced_end(code, brace)
        else:
            pos = len(code) if semi < 0 else semi + 1
    out.append(code[pos:])
    return "".join(out), external


def use_paths(code: str) -> list[tuple[str, ...]]:
    """Every path a ``use`` declaration in ``code`` names, groups expanded: ``use a::{b, c::d};``
    gives ``(a, b)`` and ``(a, c, d)``. A glob ends in ``*``. ``self`` in a group is its prefix."""
    paths: list[tuple[str, ...]] = []
    for m in _USE.finditer(code):
        tokens = _USE_TOKEN.findall(m.group(1))
        try:
            found, _ = _parse_use(tokens, 0, ())
        except IndexError:
            continue  # not a use tree this reader understands; nothing to report from it
        paths.extend(found)
    return paths


def _parse_use(tokens: list[str], i: int, prefix: tuple[str, ...]):
    segments = prefix
    if tokens[i] == "::":
        i += 1
    while True:
        t = tokens[i]
        if t == "{":
            i += 1
            found: list[tuple[str, ...]] = []
            while tokens[i] != "}":
                sub, i = _parse_use(tokens, i, segments)
                found.extend(sub)
                if tokens[i] == ",":
                    i += 1
            return found, i + 1
        if t == "*":
            return [segments + ("*",)], i + 1
        i += 1
        if t != "self" or not segments:
            segments = segments + (t,)
        if i < len(tokens) and tokens[i] == "as":
            i += 2
        if i < len(tokens) and tokens[i] == "::":
            i += 1
            continue
        return [segments], i


def crate_names_used(code: str, candidates: set[str]) -> set[str]:
    """Which of the crates in ``candidates`` (package names) ``code`` names: as the root of a
    ``use`` path (grouped or not), in ``extern crate``, or in a path anywhere (``name::item``)."""
    roots = {p[0] for p in use_paths(code)}
    roots |= set(_EXTERN_CRATE.findall(code))
    used = set()
    for dep in candidates:
        ident = dep.replace("-", "_")
        if ident in roots or re.search(rf"\b{ident}\s*::", code):
            used.add(dep)
    return used


def capabilities_used(code: str) -> set[str]:
    """Which of ``fs``, ``net``, ``process`` (the ``std`` modules) and ``unsafe`` ``code`` uses."""
    used = set()
    for path in use_paths(code):
        if len(path) > 1 and path[0] == "std" and path[1] in ("fs", "net", "process"):
            used.add(path[1])
    for name in ("fs", "net", "process"):
        if re.search(rf"\bstd\s*::\s*{name}\b", code):
            used.add(name)
    if re.search(r"\bunsafe\b", code):
        used.add("unsafe")
    return used


def source_files(crate_dir: Path) -> list[Path]:
    return sorted((crate_dir / "src").rglob("*.rs"))


def read_code(path: Path) -> tuple[str, set[str]]:
    """The code of one file with literals and test items removed, and its external test modules."""
    return drop_test_code(strip_literals(path.read_text(encoding="utf-8")))


def external_test_files(path: Path, names: set[str]) -> set[Path]:
    """The files of ``#[cfg(test)] mod <name>;`` declared in ``path``."""
    here = path.parent if path.name in ("lib.rs", "main.rs", "mod.rs") else path.parent / path.stem
    return {f for n in names for f in (here / f"{n}.rs", here / n / "mod.rs")}
