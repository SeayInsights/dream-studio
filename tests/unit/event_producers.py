"""Which registered event types does the shipped source EMIT?

A producer is a call that emits: the emitter or writer API invoked with the type as its argument,
in code a non-test entry point can reach. A quoted name in a docstring, a comment, a log line, a
membership test, a dispatch table, a SQL ``WHERE`` or a test is a mention, and a mention is not
a producer; counting one let a type nothing writes stay registered, with its route, its SPARK
vector and its required keys, for the port to carry.

WHAT COUNTS, in Python (parsed with ``ast``):

* the type (a string, or ``EventType.MEMBER`` / ``EventType.MEMBER.value``) passed to a call whose
  name says it emits (``emit``, ``_emit_event``, ``_try_emit_canonical``, ``emit_from_legacy``,
  ``append_event``, ``write_event``, ``envelope``), as a positional or a keyword argument;
* the type given as the ``event_type=`` / ``event_kind=`` argument of any call
  (``CanonicalEventEnvelope(event_type=...)``);
* the type as the value of an ``"event_type"`` / ``"event_kind"`` key of a dict literal;
* the type inside a SQL ``INSERT INTO ...`` statement, quoted.

and the site must sit in a function a non-test entry point reaches (``_reachable``).

WHAT COUNTS, in Rust (a token scan, comments and string contents are never confused with code):
the type as a string literal passed to a call whose name says it emits (``emit_and_tick``,
``emit::envelope``, ...), or as the value of an ``"event_type"`` entry; in a file that is not under
``tests/``, ``benches/`` or ``examples/``, not declared ``#[cfg(test)] mod x;``, and in an item that
is neither ``#[cfg(test)]`` nor ``#[test]``.

A type built where no literal is visible (an f-string, a table of types read at run time, a
``getattr`` on the enum) is declared, with the file and the symbol that builds it, in the caller's
``declared`` mapping; ``check_declarations`` fails a declaration whose symbol is gone or no longer
holds the type, so a declaration cannot outlive what it declares.
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

#: Where the types are declared (these hold the names, they do not write them).
DECLARATION_FILES = (
    "config/event_type_registry",
    "canonical/events/types",
    "core/events/types.py",
)
_NOT_PRODUCTION = re.compile(
    r"(^|/)(tests?|golden|benches|examples)/|(^|/)(test_[^/]*|conftest|[^/]*_test)\.py$"
)
_EMITTER = re.compile(r"(^|_)(emit|write)(_|$)|^(append_event|envelope)$")
_EVENT_CONSTRUCTOR = re.compile(r"^Canonical\w*(Event|Envelope)\w*$")
_KEYS = ("event_type", "event_kind")
_SQL_INSERT = re.compile(r"\binsert\s+(or\s+\w+\s+)?into\b", re.IGNORECASE)


def is_production(path: str) -> bool:
    """A file whose emits count: not a test, a golden, a document or a declaration of the types."""
    return not (
        _NOT_PRODUCTION.search(path)
        or path.startswith(("docs/", "canonical/python-removal"))
        or path.startswith(DECLARATION_FILES)
    )


# ---------------------------------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------------------------------


@dataclass
class _Node:
    """A function (or a module's top level): the names it uses and the types it emits."""

    path: str
    name: str
    line: int
    refs: set[str] = field(default_factory=set)
    emits: dict[str, int] = field(default_factory=dict)  # type -> line
    held: dict[str, dict[str, int]] = field(default_factory=dict)  # name -> types of its dict
    root: bool = False


class _Scan(ast.NodeVisitor):
    def __init__(self, path: str, types: set[str], member_types: dict[str, set[str]]):
        self.path = path
        self.types = types
        self.member_types = member_types
        self.nodes: list[_Node] = [_Node(path, "<module>", 1, root=True)]
        self.stack: list[_Node] = [self.nodes[0]]

    # -- scopes ------------------------------------------------------------------------------
    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for deco in node.decorator_list:
            self.visit(deco)
        self.visit(node.args)
        fn = _Node(self.path, node.name, node.lineno)
        # A decorator that REGISTERS the function (``@app.get("/x")``) makes it an entry point;
        # a wrapper (``@_with_retry``, ``@property``) does not.
        fn.root = (
            any(
                isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                for d in node.decorator_list
            )
            or (node.name.startswith("__") and node.name.endswith("__"))
            or node.name == "main"
        )
        self.nodes.append(fn)
        self.stack.append(fn)
        for stmt in node.body:
            self.visit(stmt)
        self.stack.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        # Methods of a class with bases are called by the framework that owns the base.
        for deco in node.decorator_list:
            self.visit(deco)
        for base in node.bases:
            self.visit(base)
        before = len(self.nodes)
        for stmt in node.body:
            self.visit(stmt)
        if node.bases:
            for fn in self.nodes[before:]:
                fn.root = True

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        # ``from x import f as g`` uses ``f`` through ``g``; a plain import uses nothing yet.
        self.stack[-1].refs.update(a.name for a in node.names if a.asname)

    # -- references --------------------------------------------------------------------------
    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.stack[-1].refs.add(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.stack[-1].refs.add(node.attr)
        self.generic_visit(node)

    # -- emit sites --------------------------------------------------------------------------
    def _types_in(self, expr: ast.AST) -> dict[str, int]:
        """The types ``expr`` can evaluate to, read off its shape: a string, an enum member, a
        conditional or boolean of those, a name that holds an ``{"event_type": ...}`` dict, or the
        ``event_type`` entry of such a dict. A call's own arguments are not looked into:
        ``emit(status_for("task.started"))`` reads a type, it does not emit it."""
        found: dict[str, int] = {}
        if isinstance(expr, ast.Constant):
            if isinstance(expr.value, str) and expr.value in self.types:
                found[expr.value] = expr.lineno
        elif isinstance(expr, ast.Attribute):
            if expr.attr in self.member_types:
                for t in self.member_types[expr.attr]:
                    found[t] = expr.lineno
            elif isinstance(expr.value, ast.Attribute):  # EventType.MEMBER.value
                found.update(self._types_in(expr.value))
        elif isinstance(expr, ast.IfExp):
            found.update(self._types_in(expr.body))
            found.update(self._types_in(expr.orelse))
        elif isinstance(expr, ast.BoolOp):
            for value in expr.values:
                found.update(self._types_in(value))
        elif isinstance(expr, ast.Dict):
            for key, value in zip(expr.keys, expr.values):
                if isinstance(key, ast.Constant) and key.value in _KEYS:
                    found.update(self._types_in(value))
        elif isinstance(expr, ast.Name):
            found.update(self.stack[-1].held.get(expr.id, {}))
        return found

    def _emit(self, found: dict[str, int]) -> None:
        for t, line in found.items():
            self.stack[-1].emits.setdefault(t, line)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        callee = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if _EMITTER.search(callee):
            for arg in node.args:
                self._emit(self._types_in(arg))
            for kw in node.keywords:
                self._emit(self._types_in(kw.value))
        elif _EVENT_CONSTRUCTOR.match(callee):
            for kw in node.keywords:
                if kw.arg in _KEYS:
                    self._emit(self._types_in(kw.value))
        if callee in ("getattr", "hasattr") and len(node.args) >= 2:
            name = node.args[1]
            if isinstance(name, ast.Constant) and isinstance(name.value, str):
                self.stack[-1].refs.add(name.value)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if isinstance(node.value, ast.Dict):
            held = self._types_in(node.value)
            if held:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.stack[-1].held[target.id] = held
        self.generic_visit(node)

    def visit_Expr(self, node: ast.Expr) -> None:
        if isinstance(node.value, ast.Constant):
            return  # a docstring, or a string standing alone: prose
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and _SQL_INSERT.search(node.value):
            for t in self.types:
                if f"'{t}'" in node.value:
                    self._emit({t: node.lineno})


def _entry_names(files: dict[str, str]) -> set[str]:
    """The functions ``pyproject.toml`` names as console and gui scripts."""
    text = files.get("pyproject.toml")
    if not text:
        return set()
    try:
        project = tomllib.loads(text).get("project", {})
    except tomllib.TOMLDecodeError:
        return set()
    targets = [*project.get("scripts", {}).values(), *project.get("gui-scripts", {}).values()]
    for group in project.get("entry-points", {}).values():
        targets.extend(group.values())
    return {t.split(":")[-1].split(".")[-1] for t in targets if ":" in t}


def _reachable(nodes: list[_Node], entries: set[str]) -> set[int]:
    """Indexes of the nodes a non-test entry point reaches, by NAME: a module's top level, a
    registered route, a dunder, ``main`` and a console script are entry points, and a function is
    reached when a reached node uses its name. Names are not qualified, so two functions with one
    name are reached together; that errs toward calling a writer live, never toward dead."""
    live = {i for i, n in enumerate(nodes) if n.root or n.name in entries}
    used: set[str] = set()
    for i in live:
        used |= nodes[i].refs
    changed = True
    while changed:
        changed = False
        for i, n in enumerate(nodes):
            if i not in live and n.name in used:
                live.add(i)
                used |= n.refs
                changed = True
    return live


def _graph(
    files: dict[str, str], types: set[str], members: dict[str, list[str]]
) -> tuple[list[_Node], set[int]]:
    member_types: dict[str, set[str]] = defaultdict(set)
    for t, names in members.items():
        if t in types:
            for name in names:
                member_types[name].add(t)
    nodes: list[_Node] = []
    for path, text in files.items():
        if not path.endswith(".py") or not is_production(path):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        scan = _Scan(path, types, member_types)
        scan.visit(tree)
        nodes.extend(scan.nodes)
    return nodes, _reachable(nodes, _entry_names(files))


def python_producers(
    files: dict[str, str], types: set[str], members: dict[str, list[str]]
) -> dict[str, set[str]]:
    """``{type: {"path:line", ...}}`` for every type a reachable Python call emits."""
    nodes, live = _graph(files, types, members)
    out: dict[str, set[str]] = defaultdict(set)
    for i in live:
        for t, line in nodes[i].emits.items():
            out[t].add(f"{nodes[i].path}:{line}")
    return out


# ---------------------------------------------------------------------------------------------------
# Rust
# ---------------------------------------------------------------------------------------------------

_Token = tuple[str, str]  # (kind, text): kind is "id", "str" or "p"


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


def _is_test_attr(tokens: list[_Token], i: int) -> int:
    """Length of a ``#[cfg(test)]`` or ``#[test]`` attribute starting at ``i``, else 0."""
    if tokens[i] != ("p", "#") or i + 2 >= len(tokens) or tokens[i + 1] != ("p", "["):
        return 0
    depth, j = 0, i + 1
    while j < len(tokens):
        if tokens[j] == ("p", "["):
            depth += 1
        elif tokens[j] == ("p", "]"):
            depth -= 1
            if depth == 0:
                break
        j += 1
    body = [t for k, t in tokens[i + 2 : j]]
    is_test = body == ["test"] or body == ["cfg", "(", "test", ")"]
    return j - i + 1 if is_test else 0


def _rust_without_tests(tokens: list[_Token]) -> tuple[list[_Token], set[str]]:
    """The tokens with every ``#[cfg(test)]`` / ``#[test]`` item removed, and the names of the
    out-of-line modules (``#[cfg(test)] mod probe;``) that were test-only."""
    out: list[_Token] = []
    test_mods: set[str] = set()
    i = 0
    while i < len(tokens):
        skip = _is_test_attr(tokens, i)
        if not skip:
            out.append(tokens[i])
            i += 1
            continue
        j = i + skip
        while j < len(tokens):  # further attributes belong to the same item
            more = _is_test_attr(tokens, j)
            if tokens[j] == ("p", "#") and not more:
                depth, j = 0, j + 1
                while j < len(tokens):
                    depth += tokens[j] == ("p", "[")
                    depth -= tokens[j] == ("p", "]")
                    j += 1
                    if depth == 0:
                        break
            else:
                j += more or 0
                if not more:
                    break
        k = j
        while k < len(tokens) and tokens[k] not in (("p", "{"), ("p", ";")):
            k += 1
        if k < len(tokens) and tokens[k] == ("p", ";"):
            names = [t for kind, t in tokens[j:k] if kind == "id"]
            if len(names) >= 2 and names[-2] == "mod":
                test_mods.add(names[-1])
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
    return out, test_mods


def _rust_emit_sites(tokens: list[_Token], types: set[str]) -> dict[str, int]:
    """``{type: token index}`` for each type literal that is an argument of an emitting call, or the
    value of an ``"event_type"`` entry."""
    found: dict[str, int] = {}
    stack: list[tuple[str, str]] = []  # (open bracket, the identifier before it)
    for i, (kind, text) in enumerate(tokens):
        if kind == "p" and text in "([{":
            before = tokens[i - 1] if i else ("p", "")
            if before == ("p", "!") and i >= 2:
                before = tokens[i - 2]
            stack.append((text, before[1] if before[0] == "id" else ""))
        elif kind == "p" and text in ")]}":
            if stack:
                stack.pop()
        elif kind == "str" and text in types:
            keyed = (
                i >= 2
                and tokens[i - 1][1] in (",", ":")
                and tokens[i - 2][0] == "str"
                and tokens[i - 2][1] in _KEYS
            )
            call = bool(stack) and stack[-1][0] == "(" and bool(_EMITTER.search(stack[-1][1]))
            if keyed or call:
                found.setdefault(text, i)
    return found


def rust_producers(files: dict[str, str], types: set[str]) -> dict[str, set[str]]:
    """``{type: {"path", ...}}`` for every type a shipped Rust call emits."""
    parsed: dict[str, tuple[list[_Token], set[str]]] = {}
    test_mods_by_crate: dict[str, set[str]] = defaultdict(set)
    for path, text in files.items():
        if not path.endswith(".rs") or not is_production(path):
            continue
        tokens, mods = _rust_without_tests(_rust_tokens(text))
        parsed[path] = (tokens, mods)
        test_mods_by_crate[path.split("/src/")[0]] |= mods
    out: dict[str, set[str]] = defaultdict(set)
    for path, (tokens, _mods) in parsed.items():
        stem = Path(path).stem
        if stem in test_mods_by_crate[path.split("/src/")[0]]:
            continue  # a file only a #[cfg(test)] module declares
        for t in _rust_emit_sites(tokens, types):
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
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            named = node.name == symbol
        elif isinstance(node, ast.Assign):
            named = any(isinstance(t, ast.Name) and t.id == symbol for t in node.targets)
        elif isinstance(node, ast.AnnAssign):
            named = isinstance(node.target, ast.Name) and node.target.id == symbol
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
) -> list[str]:
    """Problems with the declared dynamic producers: a symbol that is gone, that no longer holds
    the type, that nothing reachable uses, a type that now has a direct producer (the row is
    stale), a reason that says nothing."""
    nodes, live = _graph(files, types, members)
    used: set[str] = set()
    for i in live:
        used |= nodes[i].refs
    direct = python_producers(files, types, members)
    for t, where in rust_producers(files, types).items():
        direct.setdefault(t, set()).update(where)
    problems = []
    for event_type, (path, symbol, reason) in sorted(declared.items()):
        why = _symbol_holds(files, path, symbol, event_type)
        if why:
            problems.append(f"{event_type}: {why}")
        elif symbol not in used:
            problems.append(f"{event_type}: nothing reachable uses {symbol}")
        if event_type in direct:
            problems.append(f"{event_type}: has a direct producer {sorted(direct[event_type])[0]}")
        if len(reason) < 40:
            problems.append(f"{event_type}: the reason says nothing")
    return problems


def producers(
    types: set[str],
    members: dict[str, list[str]],
    files: dict[str, str],
    declared: dict[str, tuple[str, str, str]] | None = None,
) -> dict[str, set[str]]:
    """``{type: where}`` for every registered type a reachable call emits or a declaration names."""
    found: dict[str, set[str]] = defaultdict(set)
    for source in (python_producers(files, types, members), rust_producers(files, types)):
        for t, where in source.items():
            found[t] |= where
    for t, (path, symbol, _reason) in (declared or {}).items():
        if t in types:
            found[t].add(f"{path}::{symbol} (declared)")
    return found
