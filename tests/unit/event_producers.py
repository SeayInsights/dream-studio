"""Which registered event types does the shipped source EMIT?

A producer is a call that emits: one of the real event APIs invoked with the type in the position
that takes it, in code that something which RUNS reaches. A quoted name in a docstring, a comment, a
log line, a membership test, a dispatch table, a SQL ``WHERE`` or a test is a mention, and a mention
is not a producer; counting one let a type nothing writes stay registered, with its route, its SPARK
vector and its required keys, for the port to carry. Neither is a call whose name merely contains
``emit`` or ``write`` (``f.write("T")``, ``should_emit("T")``, ``write_log("T")``).

PYTHON (``tests/unit/event_producers_py.py`` says it in full): a qualified call graph over the
tracked source, resolved through imports and attribute chains to the defining module and function,
from the entry points that really run (console scripts, the programs ``USER_ENTRY_ROOTS`` and
``TOOLING_ENTRY_ROOTS`` name, modules a CI workflow, a policy or a hook starts, modules those launch).
The sinks are ``EVENT_SINKS`` (``CanonicalEventEnvelope(event_type=...)``, the spool writers); a
project function that hands a parameter to a sink is an emitter for it. A type held in a constant, a
local, a default, an ``EventType`` member, a table, a dict or the single value a function returns is
followed to the sink. A type with no literal anywhere (an f-string) is DECLARED in the caller's
``declared`` mapping with the file and the symbol that builds it.

RUST (a token scan, so comments and string contents are never confused with code): the type as a
string literal in the type position of an emitter call (``EMITTERS_RS``: ``emit_and_tick(env, "T", ..)``,
``emit::envelope(env, "T", ..)``), or as the ``event_type`` of an ``Envelope { .. }`` struct literal or
of an ``"event_type"`` entry inside an emitter call; in a function something reachable by name from
``main``, a trait method or a ``#[attribute]``-marked entry uses (a private function nothing calls
is dead, and so is one only a test calls); in a file that is not under ``tests/``, ``benches/`` or
``examples/`` and not the file of a ``mod`` declared under a test ``cfg`` (``#[cfg(test)]``,
``#[cfg(all(test, ..))]``, ``#[cfg(feature = "test-support")]``, resolved through ``#[path]`` and
``dir/mod.rs``); in an item that is not itself under a test ``cfg`` or ``#[test]``.

``check_declarations`` fails a declaration whose symbol is gone or no longer holds the type, that
nothing which runs uses, whose type gained a direct producer, or whose reason says nothing.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from tests.unit import event_producers_py as epy
from tests.unit.event_producers_py import KEYS, is_production  # noqa: F401

#: A reason shorter than this says nothing. ONE number, for the declared rows and the producerless
#: rows alike.
MIN_REASON = 40


def says_nothing(reason: str) -> bool:
    return len(reason.strip()) < MIN_REASON


# ---------------------------------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------------------------------


def python_producers(
    files: dict[str, str],
    types: set[str],
    members: dict[str, list[str]],
    extra_roots: tuple[str, ...] = (),
) -> dict[str, set[str]]:
    """``{type: {"path:line", ...}}`` for every type a call that runs emits."""
    found, _program, _live = epy.producers_of(files, types, members, extra_roots)
    return found


# ---------------------------------------------------------------------------------------------------
# Rust
# ---------------------------------------------------------------------------------------------------

_Token = tuple[str, str]  # (kind, text): kind is "id", "str" or "p"

#: The Rust functions that emit, and the position (0 based, ``self`` not counted) of the event type
#: among their arguments. A test checks each is a function the tree defines.
EMITTERS_RS: dict[str, int] = {
    "emit_and_tick": 1,
    "emit_and_project": 1,
    "emit_sdlc": 1,
    "emit_event": 1,
    "emit_operator": 1,
    "envelope": 1,
    "token_envelope": 1,
}
_ENVELOPE_STRUCT = re.compile(r"^\w*(Envelope|Event)\w*$")
#: Attributes that do not make a function an entry point.
_BENIGN_ATTRS = frozenset(
    "allow warn deny forbid expect inline cold must_use deprecated doc derive cfg cfg_attr "
    "track_caller automatically_derived rustfmt skip".split()
)


def _rust_tokens(src: str) -> list[_Token]:
    """Identifiers, string literals (decoded) and punctuation; comments and char literals dropped."""
    out: list[_Token] = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c.isspace():
            i += 1
        elif src.startswith("//", i):
            i = src.find("\n", i)
            i = n if i < 0 else i
        elif src.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if src.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif src.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        elif c == '"' or (c in "rb" and re.match(r'(b?r#*"|b")', src[i:])):
            m = re.match(r'b?(r(#*))?"', src[i:])
            assert m
            i += m.end()
            if m.group(1):  # raw string: ends at a quote and the same number of hashes
                end = src.find('"' + m.group(2), i)
                end = n if end < 0 else end
                out.append(("str", src[i:end]))
                i = end + 1 + len(m.group(2))
            else:
                buf = []
                while i < n and src[i] != '"':
                    if src[i] == "\\" and i + 1 < n:
                        buf.append(src[i : i + 2])
                        i += 2
                    else:
                        buf.append(src[i])
                        i += 1
                i += 1
                out.append(("str", "".join(buf)))
        elif c == "'":
            m = re.match(r"'(\\.[^']*|[^\\'])'", src[i:])
            if m:  # a char literal; otherwise a lifetime, which is dropped with its quote
                i += m.end()
            else:
                i += 1
        elif c.isalpha() or c == "_":
            m = re.match(r"[A-Za-z_][A-Za-z_0-9]*", src[i:])
            assert m
            out.append(("id", m.group()))
            i += m.end()
        elif c.isdigit():
            m = re.match(r"[0-9][0-9A-Za-z_.]*", src[i:])
            assert m
            i += m.end()
        else:
            out.append(("p", c))
            i += 1
    return out


def _cfg_is_test(tokens: list[_Token]) -> bool:
    """Does the ``cfg`` predicate in ``tokens`` hold only when the crate is built for test? ``test``
    and a ``feature`` whose name says test do; ``all(..)`` does when any part does, ``any(..)`` when
    every part does, ``not(..)`` never."""
    pos = 0

    def parse() -> bool:
        nonlocal pos
        kind, text = tokens[pos]
        pos += 1
        if kind == "id" and pos < len(tokens) and tokens[pos] == ("p", "("):
            pos += 1
            parts = []
            while pos < len(tokens) and tokens[pos] != ("p", ")"):
                parts.append(parse())
                if pos < len(tokens) and tokens[pos] == ("p", ","):
                    pos += 1
            pos += 1
            if text == "all":
                return any(parts)
            if text == "any":
                return bool(parts) and all(parts)
            return False  # not(..) and anything unknown
        if kind == "id" and pos + 1 < len(tokens) and tokens[pos] == ("p", "="):
            value = tokens[pos + 1][1]
            pos += 2
            return text == "feature" and "test" in value.lower()
        return kind == "id" and text == "test"

    try:
        return parse()
    except IndexError:
        return False


def _attribute_at(tokens: list[_Token], i: int) -> tuple[int, list[_Token]] | None:
    """``(index after the attribute, its inner tokens)`` for ``#[..]`` / ``#![..]`` at ``i``."""
    if i >= len(tokens) or tokens[i] != ("p", "#"):
        return None
    j = i + 1
    if j < len(tokens) and tokens[j] == ("p", "!"):
        j += 1
    if j >= len(tokens) or tokens[j] != ("p", "["):
        return None
    depth, k = 0, j
    while k < len(tokens):
        if tokens[k] == ("p", "["):
            depth += 1
        elif tokens[k] == ("p", "]"):
            depth -= 1
            if depth == 0:
                return k + 1, tokens[j + 1 : k]
        k += 1
    return None


def _is_test_attr(inner: list[_Token]) -> bool:
    if inner == [("id", "test")]:
        return True
    return bool(inner) and inner[0] == ("id", "cfg") and _cfg_is_test(inner[2:-1])


@dataclass
class _RustFile:
    tokens: list[_Token]
    #: ``#[cfg(test)] mod x;`` declarations: ``(name, #[path] value or None)``
    test_mods: list[tuple[str, str | None]] = field(default_factory=list)


def _rust_without_tests(tokens: list[_Token]) -> _RustFile:
    """The tokens with every test item removed (``#[test]``, ``#[cfg(..test..)]``, with any further
    attributes on the same item), and the out-of-line modules among them."""
    out: list[_Token] = []
    result = _RustFile(out)
    i = 0
    while i < len(tokens):
        attr = _attribute_at(tokens, i)
        if attr is None or not _is_test_attr(attr[1]):
            out.append(tokens[i])
            i += 1
            continue
        j = attr[0]
        path: str | None = None
        while (nxt := _attribute_at(tokens, j)) is not None:  # more attributes on the same item
            inner = nxt[1]
            if inner[:2] == [("id", "path"), ("p", "=")] and len(inner) > 2:
                path = inner[2][1]
            j = nxt[0]
        k = j
        while k < len(tokens) and tokens[k] not in (("p", "{"), ("p", ";")):
            k += 1
        if k < len(tokens) and tokens[k] == ("p", ";"):
            names = [t for kind, t in tokens[j:k] if kind == "id"]
            if len(names) >= 2 and names[-2] == "mod":
                result.test_mods.append((names[-1], path))
            i = k + 1
            continue
        depth = 0
        while k < len(tokens):
            depth += tokens[k] == ("p", "{")
            depth -= tokens[k] == ("p", "}")
            k += 1
            if depth == 0:
                break
        i = k
    return result


def _test_module_paths(path: str, mods: list[tuple[str, str | None]]) -> set[str]:
    """The tracked paths a file's test ``mod x;`` declarations name: ``x.rs`` beside it (or under a
    directory named for it), the directory ``x/`` (which holds ``x/mod.rs`` and every submodule: all
    test code), or the ``#[path]``."""
    here = PurePosixPath(path)
    base = here.parent if here.stem in ("lib", "main", "mod") else here.parent / here.stem
    out: set[str] = set()
    for name, custom in mods:
        if custom:
            target = here.parent / custom
            out.add(target.as_posix())
            out.add(target.parent.as_posix() + "/")
        else:
            out |= {(base / f"{name}.rs").as_posix(), (base / name).as_posix() + "/"}
    return out


@dataclass
class _Fn:
    name: str
    start: int
    open: int
    close: int
    entry: bool  # a trait method, an attribute-marked function or ``main``
    path: str = ""


def _block_kinds(tokens: list[_Token]) -> dict[int, str]:
    """For each ``{``: ``trait_impl`` / ``trait`` / ``other``, read off the item header before it."""
    kinds: dict[int, str] = {}
    for i, tok in enumerate(tokens):
        if tok != ("p", "{"):
            continue
        j = i - 1
        header: list[str] = []
        while j >= 0 and tokens[j] not in (("p", ";"), ("p", "{"), ("p", "}")):
            if tokens[j][0] == "id":
                header.append(tokens[j][1])
            j -= 1
        if "impl" in header and "for" in header:
            kinds[i] = "trait_impl"
        elif "trait" in header:
            kinds[i] = "trait"
        else:
            kinds[i] = "other"
    return kinds


def _rust_functions(tokens: list[_Token]) -> list[_Fn]:
    kinds = _block_kinds(tokens)
    fns: list[_Fn] = []
    stack: list[str] = []
    for i, (kind, text) in enumerate(tokens):
        if kind == "p" and text == "{":
            stack.append(kinds.get(i, "other"))
        elif kind == "p" and text == "}":
            if stack:
                stack.pop()
        elif kind == "id" and text == "fn" and i + 1 < len(tokens) and tokens[i + 1][0] == "id":
            j, paren = i + 2, 0
            while j < len(tokens):
                t = tokens[j]
                if t == ("p", "("):
                    paren += 1
                elif t == ("p", ")"):
                    paren -= 1
                elif paren == 0 and t in (("p", "{"), ("p", ";")):
                    break
                j += 1
            if j >= len(tokens) or tokens[j] == ("p", ";"):
                continue
            depth, k = 0, j
            while k < len(tokens):
                depth += tokens[k] == ("p", "{")
                depth -= tokens[k] == ("p", "}")
                if depth == 0:
                    break
                k += 1
            entry = tokens[i + 1][1] == "main" or (
                bool(stack) and stack[-1] in ("trait_impl", "trait")
            )
            b = i - 1  # qualifiers, then attributes, before ``fn``
            while b >= 0 and (
                tokens[b][1]
                in (
                    "pub",
                    "async",
                    "const",
                    "unsafe",
                    "extern",
                    "crate",
                    "(",
                    ")",
                    "in",
                    "super",
                    "self",
                )
                or tokens[b][0] == "str"
            ):
                b -= 1
            while b >= 0 and tokens[b] == ("p", "]"):
                depth, a = 0, b
                while a >= 0:
                    depth += tokens[a] == ("p", "]")
                    depth -= tokens[a] == ("p", "[")
                    if depth == 0:
                        break
                    a -= 1
                inner = [t for kind_, t in tokens[a + 1 : b] if kind_ == "id"]
                if inner and inner[0] not in _BENIGN_ATTRS:
                    entry = True
                b = a - 1
                if b >= 0 and tokens[b] == ("p", "#"):
                    b -= 1
            fns.append(_Fn(tokens[i + 1][1], i, j, k, entry))
    return fns


def _emit_sites(tokens: list[_Token], types: set[str]) -> dict[str, int]:
    """``{type: token index}`` for each type literal in the type position of an emitter call, or the
    ``event_type`` of an ``Envelope { .. }`` literal or of a pair inside an emitter call."""
    found: dict[str, int] = {}
    # (open bracket, the identifier before it, arguments seen so far, struct literal of an envelope)
    stack: list[list] = []
    for i, (kind, text) in enumerate(tokens):
        if kind == "p" and text in "([{":
            before = tokens[i - 1] if i else ("p", "")
            if before == ("p", "!") and i >= 2:
                before = tokens[i - 2]
            name = before[1] if before[0] == "id" else ""
            stack.append([text, name, 0, text == "{" and bool(_ENVELOPE_STRUCT.match(name))])
        elif kind == "p" and text in ")]}":
            if stack:
                stack.pop()
        elif kind == "p" and text == "," and stack:
            stack[-1][2] += 1
        elif kind == "str" and text in types:
            top = stack[-1] if stack else None
            call = (
                top is not None
                and top[0] == "("
                and top[1] in EMITTERS_RS
                and top[2] == EMITTERS_RS[top[1]]
            )
            in_emitter = any(f[0] == "(" and f[1] in EMITTERS_RS for f in stack)
            in_struct = any(f[3] for f in stack)
            back = tokens[max(0, i - 9) : i]
            field_init = False
            for j in range(len(back) - 1, 0, -1):
                if back[j][1] in (",", ";", "{", "}"):
                    break
                if back[j] == ("p", ":") and back[j - 1] == ("id", "event_type"):
                    field_init = in_struct
                    break
            pair = (
                i >= 2
                and tokens[i - 1][1] in (",", ":")
                and tokens[i - 2][0] == "str"
                and tokens[i - 2][1] in KEYS
                and in_emitter
            )
            if call or field_init or pair:
                found.setdefault(text, i)
    return found


def rust_producers(files: dict[str, str], types: set[str]) -> dict[str, set[str]]:
    """``{type: {"path", ...}}`` for every type a shipped Rust call that runs emits."""
    parsed: dict[str, _RustFile] = {}
    test_paths: set[str] = set()
    for path, text in files.items():
        if not path.endswith(".rs") or not is_production(path):
            continue
        parsed[path] = _rust_without_tests(_rust_tokens(text))
        test_paths |= _test_module_paths(path, parsed[path].test_mods)
    live_files = {
        p: f
        for p, f in parsed.items()
        if p not in test_paths and not any(t.endswith("/") and p.startswith(t) for t in test_paths)
    }
    fns: dict[str, list[_Fn]] = {}
    always: set[str] = set()  # names used outside every function body
    by_name: dict[str, list[tuple[str, _Fn]]] = defaultdict(list)
    uses: dict[tuple[str, int], set[str]] = {}
    for path, rf in live_files.items():
        found = _rust_functions(rf.tokens)
        for fn in found:
            fn.path = path
            by_name[fn.name].append((path, fn))
            uses[(path, fn.start)] = {t for k, t in rf.tokens[fn.open : fn.close + 1] if k == "id"}
        fns[path] = found
        inside = [False] * len(rf.tokens)
        for fn in found:
            for x in range(fn.open, fn.close + 1):
                inside[x] = True
        for x, (kind, text) in enumerate(rf.tokens):
            after_fn = x > 0 and rf.tokens[x - 1] == ("id", "fn")
            if kind == "id" and not inside[x] and not after_fn:
                always.add(text)
    live: set[tuple[str, int]] = set()
    queue: list[_Fn] = []

    def reach(fn: _Fn) -> None:
        if (fn.path, fn.start) not in live:
            live.add((fn.path, fn.start))
            queue.append(fn)

    for found in fns.values():
        for fn in found:
            if fn.entry:
                reach(fn)
    for name in always:
        for _path, fn in by_name.get(name, ()):
            reach(fn)
    while queue:
        fn = queue.pop()
        for name in uses[(fn.path, fn.start)]:
            for _path, callee in by_name.get(name, ()):
                reach(callee)
    out: dict[str, set[str]] = defaultdict(set)
    for path, rf in live_files.items():
        for t, i in _emit_sites(rf.tokens, types).items():
            holder = [f for f in fns[path] if f.open <= i <= f.close]
            if holder:
                inner = min(holder, key=lambda f: f.close - f.open)
                if (path, inner.start) not in live:
                    continue
            out[t].add(path)
    return out


# ---------------------------------------------------------------------------------------------------
# The whole answer, and the declarations of types built dynamically
# ---------------------------------------------------------------------------------------------------


def _symbol_holds(files: dict[str, str], path: str, symbol: str, event_type: str) -> str | None:
    """None when ``symbol`` (a function, a class or a module-level name) in ``path`` holds the
    type as a string; else why not."""
    text = files.get(path)
    if text is None or not is_production(path):
        return f"{path} is not a tracked production file"
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return f"{path} does not parse"
    leaf = symbol.rsplit(".", 1)[-1]  # ``Class.method`` names the method
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            named = node.name == leaf
        elif isinstance(node, ast.Assign):
            named = any(isinstance(t, ast.Name) and t.id == leaf for t in node.targets)
        elif isinstance(node, ast.AnnAssign):
            named = isinstance(node.target, ast.Name) and node.target.id == leaf
        else:
            continue
        if named and any(
            isinstance(s, ast.Constant) and s.value == event_type for s in ast.walk(node)
        ):
            return None
    return f"{path} has no function or table named {symbol} holding {event_type!r}"


def check_declarations(
    declared: dict[str, tuple[str, str, str]],
    files: dict[str, str],
    types: set[str],
    members: dict[str, list[str]],
    extra_roots: tuple[str, ...] = (),
) -> list[str]:
    """Problems with the declared dynamic producers: a symbol that is gone, that no longer holds
    the type, that nothing which runs uses, a type that now has a direct producer (the row is
    stale), a reason that says nothing."""
    direct, program, live = epy.producers_of(files, types, members, extra_roots)
    used = epy.used_symbols(program, live)
    for t, where in rust_producers(files, types).items():
        direct.setdefault(t, set()).update(where)
    problems = []
    for event_type, (path, symbol, reason) in sorted(declared.items()):
        why = _symbol_holds(files, path, symbol, event_type)
        key = epy.symbol_key(path, symbol)
        if why:
            problems.append(f"{event_type}: {why}")
        elif key not in used and key not in live:
            problems.append(f"{event_type}: nothing reachable uses {symbol}")
        if event_type in direct:
            problems.append(f"{event_type}: has a direct producer {sorted(direct[event_type])[0]}")
        if says_nothing(reason):
            problems.append(f"{event_type}: the reason says nothing")
    return problems


def producers(
    types: set[str],
    members: dict[str, list[str]],
    files: dict[str, str],
    declared: dict[str, tuple[str, str, str]] | None = None,
    extra_roots: tuple[str, ...] = (),
) -> dict[str, set[str]]:
    """``{type: where}`` for every registered type a call that runs emits or a declaration names."""
    found: dict[str, set[str]] = defaultdict(set)
    for source in (
        python_producers(files, types, members, extra_roots),
        rust_producers(files, types),
    ):
        for t, where in source.items():
            found[t] |= where
    for t, (path, symbol, _reason) in (declared or {}).items():
        if t in types:
            found[t].add(f"{path}::{symbol} (declared)")
    return found
