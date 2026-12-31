"""The Python half of the producer guard: a qualified call graph from real entry points.

``tests/unit/event_producers.py`` says what counts as a producer. This module answers the two
questions that decide it for Python: WHICH CODE RUNS, and WHICH CALL EMITS.

WHICH CODE RUNS. A module's top level runs when something that runs imports it; a function runs
when something that runs calls or references it. Names are resolved the way Python resolves them
(``ast``, no import is executed): a bare name through the enclosing scopes, an imported name or an
attribute chain (``a.b.f``, ``mod.Class.method``, ``self.helper``, ``obj.method`` where ``obj``
holds an instance the scan can see built) to the module and function that DEFINE it. Two functions
that share a name are two functions; a local variable called ``w`` does not revive ``def w``.

What runs from outside the graph, and nothing else, is an entry point:

* a console or gui script of ``pyproject.toml`` (the function it names, and its module);
* a program someone starts: ``USER_ENTRY_ROOTS`` / ``TOOLING_ENTRY_ROOTS`` of
  ``core.gates.python_inventory`` and a module a CI workflow, a policy manifest, the Makefile or a
  git hook names with ``-m`` or by path (``scripts/`` is a contributor's convenience that nothing
  runs, so it is not a root). Such a module's ``if __name__ == "__main__":`` block runs too;
* a module another running module launches by path or ``-m`` (``python_inventory.launch_targets``).

A function is NOT an entry point because it is called ``main``, is a dunder, or carries a decorator.
A decorator that hands the function to something is a registration (``@app.post(...)``,
``@register``): the function runs when the module that registers it runs. A wrapper from the
standard library (``@functools.lru_cache``, ``@staticmethod``) hands it to nothing.

Code that cannot execute is not read: a block after ``return`` / ``raise`` / ``break`` /
``continue``, an ``if False:`` / ``if TYPE_CHECKING:`` body, a lambda nothing calls or passes on.

WHICH CALL EMITS. Only the real event APIs (``EVENT_SINKS``), by their qualified names, with the
position of the type in each: ``CanonicalEventEnvelope(event_type=...)`` and the spool writer's
``write_event(envelope_dict)``. A project function that passes one of its parameters on to a sink is
an emitter for that parameter (``_emit(kind, ...)``), found by a fixpoint, so a call
``_emit("task.created", ...)`` emits it and ``write_log("task.created")`` or ``f.write(...)`` does
not. The type reaches the sink as a string, an ``EventType.MEMBER[.value]`` / ``EventType["MEMBER"]``
/ ``getattr(EventType, "MEMBER")``, a name that holds one (a constant, a local, a default), a
``{"event_type": ...}`` / ``dict(event_type=...)`` / ``ev["event_type"] = ...`` dict, a table
subscript (``TABLE[key]``), a conditional of those, the value a project function returns, or a
``functools.partial`` of an emitter. A type with no literal anywhere (an f-string) is declared.
"""

from __future__ import annotations

import ast
import re
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Iterable

KEYS = ("event_type", "event_kind")
#: Where the types are declared (these hold the names, they do not write them).
DECLARATION_FILES = (
    "config/event_type_registry",
    "canonical/events/types",
    "core/events/types.py",
)
_NOT_PRODUCTION = re.compile(
    r"(^|/)(tests?|golden|benches|examples)/|(^|/)(test_[^/]*|conftest|[^/]*_test)\.py$"
)
_SQL_INSERT = re.compile(r"\binsert\s+(or\s+\w+\s+)?into\b", re.IGNORECASE)
#: Base classes whose subclasses carry data, not behaviour a framework calls.
_PLAIN_BASES = frozenset(
    "object Exception BaseException ValueError RuntimeError KeyError TypeError OSError "
    "Enum IntEnum StrEnum Flag NamedTuple TypedDict Protocol ABC Generic dict list set str int "
    "tuple".split()
)
_DEPTH = 24


@dataclass(frozen=True)
class Sink:
    """An event API: ``kind`` "type" takes the event type itself, "dict" takes an event dict whose
    ``event_type`` entry is the type. ``arg`` is the positional index (``self`` not counted)."""

    kind: str
    arg: int | None
    kw: tuple[str, ...]


#: The primitive event APIs, by qualified name. A test checks each names a real definition.
EVENT_SINKS: dict[str, Sink] = {
    "canonical.events.envelope.CanonicalEventEnvelope": Sink("type", None, ("event_type",)),
    "spool.writer.write_event": Sink("dict", 0, ("envelope",)),
    "spool.ingestor._write_to_dual_canonical": Sink("dict", 0, ("envelope",)),
}


# ---------------------------------------------------------------------------------------------------
# The program: modules, scopes, nodes
# ---------------------------------------------------------------------------------------------------


def is_production(path: str) -> bool:
    """A file whose emits count: not a test, a golden, a document or a declaration of the types."""
    return not (
        _NOT_PRODUCTION.search(path)
        or path.startswith(("docs/", "canonical/python-removal"))
        or path.startswith(DECLARATION_FILES)
    )


def module_name(path: str) -> str:
    return (
        PurePosixPath(path).with_suffix("").as_posix().replace("/", ".").removesuffix(".__init__")
    )


@dataclass
class _Node:
    """A thing that runs: a module's top level, its ``__main__`` block, a function or a lambda;
    or a class (reached when it is built or referenced)."""

    key: str
    kind: str  # module | main | function | lambda | class
    path: str
    module: str
    line: int
    body: list[ast.stmt] = field(default_factory=list)
    scope: Any = None
    ast_node: Any = None
    cls: str | None = None  # the class a method belongs to
    static: bool = False
    classmethod: bool = False
    params: list[str] = field(default_factory=list)
    returns: list[ast.expr] = field(default_factory=list)
    refs: set[str] = field(default_factory=set)
    emits: dict[str, int] = field(default_factory=dict)
    calls: list["_Call"] = field(default_factory=list)
    type_params: set[str] = field(default_factory=set)
    dict_params: set[str] = field(default_factory=set)


@dataclass
class _Call:
    node: _Node
    callee: frozenset
    args: list[ast.expr]
    keywords: list[ast.keyword]
    line: int
    scope: Any


@dataclass
class _Class:
    key: str
    module: str
    name: str
    ast_node: ast.ClassDef
    scope: Any
    outer: Any
    attrs: dict[str, list] = field(default_factory=lambda: defaultdict(list))


class _Scope:
    def __init__(self, module: str, parent: "_Scope | None", kind: str, node: _Node | None = None):
        self.module = module
        self.parent = parent
        self.kind = kind  # module | function | class
        self.node = node
        self.binds: dict[str, list[tuple]] = defaultdict(list)
        self.cls: _Class | None = None
        self.globals: set[str] = set()


def _static_truth(test: ast.expr) -> bool | None:
    if isinstance(test, ast.Constant):
        return bool(test.value)
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return False
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return False
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _static_truth(test.operand)
        return None if inner is None else not inner
    return None


def _is_main_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If):
        return False
    t = node.test
    return (
        isinstance(t, ast.Compare)
        and isinstance(t.left, ast.Name)
        and t.left.id == "__name__"
        and len(t.comparators) == 1
        and isinstance(t.comparators[0], ast.Constant)
        and t.comparators[0].value == "__main__"
    )


def _flatten(stmts: Iterable[ast.stmt]) -> Iterable[ast.stmt]:
    """The statements that can execute: an ``if`` with a constant test is replaced by the branch
    that runs, and nothing after a ``return`` / ``raise`` / ``break`` / ``continue`` is read."""
    for s in stmts:
        if isinstance(s, ast.If) and not _is_main_guard(s):
            truth = _static_truth(s.test)
            if truth is not None:
                yield from _flatten(s.body if truth else s.orelse)
                continue
        yield s
        if isinstance(s, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
            return


class Program:
    def __init__(self, files: dict[str, str], types: set[str], members: dict[str, list[str]]):
        self.types = types
        self.member_types: dict[str, set[str]] = defaultdict(set)
        for t, names in members.items():
            if t in types:
                for name in names:
                    self.member_types[name].add(t)
        self.mods: dict[str, _Scope] = {}
        self.paths: dict[str, str] = {}
        self.is_pkg: dict[str, bool] = {}
        self.nodes: dict[str, _Node] = {}
        self.classes: dict[str, _Class] = {}
        self.fn_of: dict[int, _Node] = {}
        self.lambda_of: dict[int, _Node] = {}
        self.main_of: dict[str, _Node] = {}
        self.class_of: dict[int, _Class] = {}
        self._memo: dict[Any, frozenset] = {}
        self._busy: set[Any] = set()
        self._mro_cache: dict[str, list[str]] = {}
        self._subs: dict[str, set[str]] | None = None
        self.sources: dict[str, str] = {}
        parsed: dict[str, ast.Module] = {}
        for path, text in sorted(files.items()):
            if not path.endswith(".py") or not is_production(path):
                continue
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError):
                continue
            mod = module_name(path)
            if mod in self.mods:  # a.py and a/__init__.py: the package wins
                continue
            parsed[mod] = tree
            self.paths[mod] = path
            self.is_pkg[mod] = path.endswith("__init__.py")
            self.sources[mod] = text
            scope = _Scope(mod, None, "module")
            self.mods[mod] = scope
            top = _Node(f"{mod}:<module>", "module", path, mod, 1, scope=scope)
            top.body = [s for s in tree.body if not _is_main_guard(s)]
            scope.node = top
            self.nodes[top.key] = top
            main_ifs = [s for s in tree.body if _is_main_guard(s)]
            if main_ifs:
                main = _Node(f"{mod}:<main>", "main", path, mod, main_ifs[0].lineno, scope=scope)
                main.body = [s for i in main_ifs for s in i.body]
                self.nodes[main.key] = main
                self.main_of[mod] = main
        for mod in parsed:
            scope = self.mods[mod]
            self._declare_block(scope, list(_flatten(scope.node.body)), mod, [])
            if mod in self.main_of:
                self._declare_block(scope, list(_flatten(self.main_of[mod].body)), mod, [])
        self._analyse()

    # -- declaration (pass 1): what each scope binds ----------------------------------------------
    def _key(self, mod: str, qual: list[str], line: int) -> str:
        key = f"{mod}:{'.'.join(qual)}"
        return key if key not in self.nodes and key not in self.classes else f"{key}@{line}"

    def _abs_module(self, scope: _Scope, level: int, name: str | None) -> str | None:
        if not level:
            return name
        pkg = scope.module if self.is_pkg.get(scope.module) else scope.module.rpartition(".")[0]
        parts = pkg.split(".") if pkg else []
        if level > 1:
            parts = parts[: len(parts) - (level - 1)]
        base = ".".join(parts)
        if name:
            return f"{base}.{name}" if base else name
        return base or None

    def _declare_block(self, scope: _Scope, stmts: list[ast.stmt], mod: str, qual: list[str]):
        for s in stmts:
            self._declare(scope, s, mod, qual)

    def _bind_target(self, scope: _Scope, target: ast.expr, binder: tuple) -> None:
        if isinstance(target, ast.Name):
            home = self.mods[scope.module] if target.id in scope.globals else scope
            home.binds[target.id].append(binder)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self._bind_target(scope, elt, ("unknown",))
        elif isinstance(target, ast.Starred):
            self._bind_target(scope, target.value, ("unknown",))
        elif (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Name)
            and isinstance(target.slice, ast.Constant)
            and target.slice.value in KEYS
            and binder[0] == "expr"
        ):
            scope.binds[target.value.id].append(("setkey", binder[1], binder[2]))
        elif (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and scope.kind == "function"
            and scope.cls is not None
            and scope.node is not None
            and scope.node.params
            and target.value.id == scope.node.params[0]
        ):
            scope.cls.attrs[target.attr].append(binder)

    def _declare(self, scope: _Scope, s: ast.stmt, mod: str, qual: list[str]) -> None:
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._declare_function(scope, s, mod, qual)
        elif isinstance(s, ast.ClassDef):
            self._declare_class(scope, s, mod, qual)
        elif isinstance(s, ast.Assign):
            for t in s.targets:
                self._bind_target(scope, t, ("expr", s.value, scope))
            self._declare_lambdas(scope, s.value, mod, qual, bound=isinstance(s.value, ast.Lambda))
        elif isinstance(s, ast.AnnAssign):
            if s.value is not None:
                self._bind_target(scope, s.target, ("expr", s.value, scope))
        elif isinstance(s, (ast.AugAssign,)):
            pass
        elif isinstance(s, ast.Import):
            for a in s.names:
                if a.asname:
                    scope.binds[a.asname].append(("mod", a.name))
                else:
                    scope.binds[a.name.split(".")[0]].append(("mod", a.name.split(".")[0]))
        elif isinstance(s, ast.ImportFrom):
            base = self._abs_module(scope, s.level, s.module)
            for a in s.names:
                if base is not None and a.name != "*":
                    scope.binds[a.asname or a.name].append(("from", base, a.name))
        elif isinstance(s, (ast.For, ast.AsyncFor)):
            self._bind_target(scope, s.target, ("unknown",))
            self._declare_block(scope, list(_flatten(s.body)), mod, qual)
            self._declare_block(scope, list(_flatten(s.orelse)), mod, qual)
        elif isinstance(s, ast.While):
            self._declare_block(scope, list(_flatten(s.body)), mod, qual)
            self._declare_block(scope, list(_flatten(s.orelse)), mod, qual)
        elif isinstance(s, ast.If):
            self._declare_block(scope, list(_flatten(s.body)), mod, qual)
            self._declare_block(scope, list(_flatten(s.orelse)), mod, qual)
        elif isinstance(s, (ast.With, ast.AsyncWith)):
            for item in s.items:
                if item.optional_vars is not None:
                    self._bind_target(scope, item.optional_vars, ("expr", item.context_expr, scope))
            self._declare_block(scope, list(_flatten(s.body)), mod, qual)
        elif isinstance(s, ast.Try) or s.__class__.__name__ == "TryStar":
            self._declare_block(scope, list(_flatten(s.body)), mod, qual)
            for h in s.handlers:
                if h.name:
                    scope.binds[h.name].append(("unknown",))
                self._declare_block(scope, list(_flatten(h.body)), mod, qual)
            self._declare_block(scope, list(_flatten(s.orelse)), mod, qual)
            self._declare_block(scope, list(_flatten(s.finalbody)), mod, qual)
        elif isinstance(s, ast.Match):
            for case in s.cases:
                self._declare_block(scope, list(_flatten(case.body)), mod, qual)
        elif isinstance(s, ast.Return) and scope.kind == "function" and scope.node:
            if s.value is not None:
                scope.node.returns.append(s.value)

    def _declare_lambdas(self, scope, expr, mod, qual, bound: bool) -> None:
        for n in ast.walk(expr):
            if isinstance(n, ast.Lambda) and id(n) not in self.lambda_of:
                key = self._key(mod, [*qual, f"<lambda>{n.lineno}"], n.lineno)
                node = _Node(key, "lambda", self.paths[mod], mod, n.lineno, ast_node=n)
                node.scope = _Scope(mod, scope, "function", node)
                node.params = [a.arg for a in n.args.args]
                node.body = [ast.Expr(value=n.body)]
                for i, a in enumerate(n.args.args):
                    node.scope.binds[a.arg].append(("param", node, i))
                self.lambda_of[id(n)] = node
                self.nodes[key] = node

    def _declare_function(self, scope, s, mod: str, qual: list[str]) -> None:
        in_class = scope.kind == "class"
        key = self._key(mod, [*qual, s.name], s.lineno)
        node = _Node(key, "function", self.paths[mod], mod, s.lineno, ast_node=s)
        node.body = list(_flatten(s.body))
        node.cls = scope.cls.key if in_class and scope.cls else None
        decos = {self._deco_name(d) for d in s.decorator_list}
        node.static = "staticmethod" in decos
        node.classmethod = "classmethod" in decos
        a = s.args
        node.params = [x.arg for x in (*a.posonlyargs, *a.args)]
        node.scope = _Scope(mod, scope, "function", node)
        node.scope.cls = scope.cls if in_class else None
        node.scope.globals = {n for g in ast.walk(s) if isinstance(g, ast.Global) for n in g.names}
        for i, p in enumerate((*a.posonlyargs, *a.args)):
            node.scope.binds[p.arg].append(("param", node, i))
        for p in (*a.kwonlyargs, a.vararg, a.kwarg):
            if p is not None:
                node.scope.binds[p.arg].append(("unknown",))
        self.nodes[key] = node
        self.fn_of[id(s)] = node
        scope.binds[s.name].append(("fn", key))
        self._declare_block(node.scope, node.body, mod, [*qual, s.name])

    @staticmethod
    def _deco_name(d: ast.expr) -> str:
        if isinstance(d, ast.Call):
            d = d.func
        return d.id if isinstance(d, ast.Name) else getattr(d, "attr", "")

    def _declare_class(self, scope, s: ast.ClassDef, mod: str, qual: list[str]) -> None:
        key = self._key(mod, [*qual, s.name], s.lineno)
        cscope = _Scope(mod, scope, "class")
        cls = _Class(key, mod, s.name, s, cscope, scope)
        cscope.cls = cls
        self.classes[key] = cls
        self.class_of[id(s)] = cls
        node = _Node(key, "class", self.paths[mod], mod, s.lineno, ast_node=s, scope=cscope)
        self.nodes[key] = node
        scope.binds[s.name].append(("cls", key))
        self._declare_block(cscope, list(_flatten(s.body)), mod, [*qual, s.name])

    # -- resolution --------------------------------------------------------------------------------
    def _is_project(self, name: str) -> bool:
        return name in self.mods or any(m.startswith(name + ".") for m in self.mods)

    def _module_binding(self, name: str) -> frozenset:
        if name in self.mods:
            return frozenset({("mod", name)})
        if self._is_project(name):
            return frozenset({("pkg", name)})
        return frozenset({("ext", name)})

    def resolve_name(self, scope: _Scope, name: str) -> frozenset:
        s: _Scope | None = scope
        first = True
        while s is not None:
            if s.kind != "class" or first:
                if name in s.binds:
                    return self._memoised(("n", id(s), name), lambda s=s: self._binders(s, name))
            first = False
            s = s.parent
        return frozenset()

    def _memoised(self, key, make) -> frozenset:
        if key in self._memo:
            return self._memo[key]
        if key in self._busy:
            return frozenset()
        self._busy.add(key)
        try:
            value = make()
        finally:
            self._busy.discard(key)
        self._memo[key] = value
        return value

    def _binders(self, scope: _Scope, name: str) -> frozenset:
        out: set = set()
        for b in scope.binds[name]:
            out |= self._binder(scope, name, b)
        if scope.kind == "module" and any(b[0] in ("expr", "setkey") for b in scope.binds[name]):
            out.add(("var", f"{scope.module}:{name}"))
        return frozenset(out)

    def _binder(self, scope: _Scope, name: str, b: tuple) -> frozenset:
        kind = b[0]
        if kind == "mod":
            return self._module_binding(b[1])
        if kind == "from":
            return self._from_import(b[1], b[2])
        if kind == "fn":
            return frozenset({("fn", b[1], False)})
        if kind == "cls":
            return frozenset({("cls", b[1])})
        if kind == "expr":
            return self.resolve(b[2], b[1])
        if kind == "param":
            return self._param(b[1], b[2])
        return frozenset()

    def _from_import(self, mod: str, name: str) -> frozenset:
        def make() -> frozenset:
            out: set = set()
            scope = self.mods.get(mod)
            if scope is not None and name in scope.binds:
                out |= self._binders(scope, name)
            sub = f"{mod}.{name}"
            if self._is_project(sub):
                out |= self._module_binding(sub)
            if scope is None and not self._is_project(mod):
                out.add(("ext", sub))
            elif not out and scope is None and self._is_project(mod):
                out.add(("pkg", sub))
            return frozenset(out)

        return self._memoised(("f", mod, name), make)

    def _param(self, node: _Node, i: int) -> frozenset:
        out: set = set()
        if i == 0 and node.cls and not node.static and node.kind == "function":
            out.add(("cls", node.cls) if node.classmethod else ("inst", node.cls))
            return frozenset(out)
        a = node.ast_node.args if node.kind == "function" else None
        if a is None:
            return frozenset()
        params = [*a.posonlyargs, *a.args]
        if i >= len(params):
            return frozenset()
        ann = params[i].annotation
        defining = node.scope.parent
        if ann is not None:
            for n in ast.walk(ann):
                if isinstance(n, (ast.Name, ast.Attribute)):
                    for b in self.resolve(defining, n):
                        if b[0] == "cls":
                            out.add(("inst", b[1]))
        defaults = a.defaults
        offset = len(params) - len(defaults)
        if i >= offset:
            out |= self.resolve(defining, defaults[i - offset])
        return frozenset(out)

    def resolve(self, scope: _Scope, expr: ast.expr, depth: int = 0) -> frozenset:
        if depth > _DEPTH:
            return frozenset()
        if isinstance(expr, ast.Name):
            return self.resolve_name(scope, expr.id)
        if isinstance(expr, ast.Attribute):
            return self._attr(self.resolve(scope, expr.value, depth + 1), expr.attr)
        if isinstance(expr, ast.Call):
            return self._call_value(scope, expr, depth)
        if isinstance(expr, ast.Lambda):
            node = self.lambda_of.get(id(expr))
            return frozenset({("fn", node.key, False)}) if node else frozenset()
        if isinstance(expr, ast.IfExp):
            return self.resolve(scope, expr.body, depth + 1) | self.resolve(
                scope, expr.orelse, depth + 1
            )
        if isinstance(expr, ast.BoolOp):
            out: frozenset = frozenset()
            for v in expr.values:
                out |= self.resolve(scope, v, depth + 1)
            return out
        if isinstance(expr, ast.Await):
            return self.resolve(scope, expr.value, depth + 1)
        return frozenset()

    def _call_value(self, scope, call: ast.Call, depth: int) -> frozenset:
        out: set = set()
        if isinstance(call.func, ast.Name) and call.func.id == "super" and scope.cls is not None:
            return frozenset({("super", scope.cls.key)})
        if (
            isinstance(call.func, ast.Name)
            and call.func.id == "getattr"
            and len(call.args) >= 2
            and isinstance(call.args[1], ast.Constant)
            and isinstance(call.args[1].value, str)
        ):
            return self._attr(self.resolve(scope, call.args[0], depth + 1), call.args[1].value)
        for b in self.resolve(scope, call.func, depth + 1):
            if b[0] == "cls":
                out.add(("inst", b[1]))
            elif b[0] == "fn":
                out |= self._returns(b[1])
            elif b[0] == "ext":
                out.add(("ext", b[1] + "()"))
        return frozenset(out)

    def _returns(self, key: str) -> frozenset:
        def make() -> frozenset:
            node = self.nodes.get(key)
            if node is None or node.kind != "function":
                return frozenset()
            out: set = set()
            for r in node.returns:
                out |= {
                    b for b in self.resolve(node.scope, r) if b[0] in ("inst", "cls", "fn", "mod")
                }
            ann = node.ast_node.returns
            if not out and ann is not None:
                for n in ast.walk(ann):
                    if isinstance(n, (ast.Name, ast.Attribute)):
                        for b in self.resolve(node.scope.parent, n):
                            if b[0] == "cls":
                                out.add(("inst", b[1]))
            return frozenset(out)

        return self._memoised(("r", key), make)

    # -- classes -----------------------------------------------------------------------------------
    def mro(self, key: str) -> list[str]:
        if key in self._mro_cache:
            return self._mro_cache[key]
        self._mro_cache[key] = [key]
        order = [key]
        cls = self.classes[key]
        for base in cls.ast_node.bases:
            for b in self.resolve(cls.outer, base):
                if b[0] == "cls" and b[1] not in order:
                    for k in self.mro(b[1]):
                        if k not in order:
                            order.append(k)
        self._mro_cache[key] = order
        return order

    def _external_base(self, key: str) -> bool:
        """Is any base of the class a framework class (not ours, not a plain data base)?"""
        cls = self.classes[key]
        for base in cls.ast_node.bases:
            bound = self.resolve(cls.outer, base)
            if any(b[0] in ("cls", "inst") for b in bound):
                continue
            leaf = base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")
            if leaf and leaf not in _PLAIN_BASES:
                return True
        return False

    def subclasses(self, key: str) -> set[str]:
        if self._subs is None:
            subs: dict[str, set[str]] = defaultdict(set)
            for k in self.classes:
                for parent in self.mro(k)[1:]:
                    subs[parent].add(k)
            self._subs = subs
        return self._subs.get(key, set())

    def _member(self, cls_key: str, name: str, via: str, skip_self: bool = False) -> frozenset:
        out: set = set()
        owners = self.mro(cls_key)[1:] if skip_self else self.mro(cls_key)
        found = False
        for k in owners:
            c = self.classes[k]
            if name in c.scope.binds:
                found = True
                for b in self._binders(c.scope, name):
                    out.add(self._bound(b, via))
                break
        for k in owners:
            for binder in self.classes[k].attrs.get(name, ()):
                out |= self._binder(self.classes[k].scope, name, binder)
        if found and via == "inst":
            for sub in self.subclasses(cls_key):
                c = self.classes[sub]
                if name in c.scope.binds:
                    for b in self._binders(c.scope, name):
                        out.add(self._bound(b, via))
        return frozenset(out)

    def _bound(self, b: tuple, via: str) -> tuple:
        if b[0] != "fn":
            return b
        node = self.nodes.get(b[1])
        if node is None or node.cls is None:
            return b
        if via == "inst":
            return ("fn", b[1], not node.static)
        return ("fn", b[1], node.classmethod)

    def _attr(self, bases: frozenset, attr: str) -> frozenset:
        out: set = set()
        for b in bases:
            kind = b[0]
            if kind == "mod":
                scope = self.mods[b[1]]
                if attr in scope.binds:
                    out |= self._binders(scope, attr)
                sub = f"{b[1]}.{attr}"
                if self._is_project(sub):
                    out |= self._module_binding(sub)
            elif kind == "pkg":
                sub = f"{b[1]}.{attr}"
                out |= self._module_binding(sub) if self._is_project(sub) else frozenset()
            elif kind == "ext":
                out.add(("ext", f"{b[1]}.{attr}"))
            elif kind in ("inst", "cls"):
                out |= self._member(b[1], attr, kind)
            elif kind == "super":
                out |= self._member(b[1], attr, "inst", skip_self=True)
        return frozenset(out)

    # -- the walk (pass 2): edges, calls, emit sites -----------------------------------------------
    def _analyse(self) -> None:
        for node in list(self.nodes.values()):
            if node.kind != "class":
                _Walker(self, node).run()
        self._flow()

    def type_value(self, scope, expr, depth: int = 0) -> dict[str, int]:
        """The registered types ``expr`` can evaluate to, with the line of each."""
        found: dict[str, int] = {}
        if depth > _DEPTH:
            return found
        t = self.type_value
        if isinstance(expr, ast.Constant):
            if isinstance(expr.value, str) and expr.value in self.types:
                found[expr.value] = expr.lineno
        elif isinstance(expr, ast.JoinedStr):
            if all(isinstance(v, ast.Constant) for v in expr.values):
                text = "".join(str(v.value) for v in expr.values)
                if text in self.types:
                    found[text] = expr.lineno
        elif isinstance(expr, ast.Attribute):
            if self._is_enum(scope, expr.value) and expr.attr in self.member_types:
                for ty in self.member_types[expr.attr]:
                    found[ty] = expr.lineno
            elif expr.attr == "value":
                found.update(t(scope, expr.value, depth + 1))
            else:
                found.update(self._through_bindings(expr, scope, depth))
        elif isinstance(expr, ast.Subscript):
            if self._is_enum(scope, expr.value):
                key = expr.slice
                if isinstance(key, ast.Constant) and key.value in self.member_types:
                    for ty in self.member_types[key.value]:
                        found[ty] = expr.lineno
            else:
                found.update(self._table_values(scope, expr.value, depth))
        elif isinstance(expr, ast.IfExp):
            found.update(t(scope, expr.body, depth + 1))
            found.update(t(scope, expr.orelse, depth + 1))
        elif isinstance(expr, ast.BoolOp):
            for v in expr.values:
                found.update(t(scope, v, depth + 1))
        elif isinstance(expr, ast.Name):
            found.update(self._through_bindings(expr, scope, depth))
        elif isinstance(expr, ast.Call):
            found.update(self._call_types(scope, expr, depth))
        return found

    def _is_enum(self, scope, expr) -> bool:
        for b in self.resolve(scope, expr):
            if (
                b[0] in ("ext", "cls")
                and re.split(r"[.:]", b[1].removesuffix("()"))[-1] == "EventType"
            ):
                return True
        return False

    def _through_bindings(self, expr, scope, depth: int) -> dict[str, int]:
        """What a name (or ``mod.NAME``) holds: the types its assignments, its default or the
        constant it was imported from evaluate to."""
        found: dict[str, int] = {}
        if isinstance(expr, ast.Name):
            s: _Scope | None = scope
            first = True
            while s is not None:
                if (s.kind != "class" or first) and expr.id in s.binds:
                    for b in s.binds[expr.id]:
                        found.update(self._binder_types(s, expr.id, b, depth))
                    return found
                first = False
                s = s.parent
            return found
        if isinstance(expr, ast.Attribute):
            for b in self.resolve(scope, expr.value):
                if b[0] == "mod":
                    ms = self.mods[b[1]]
                    for binder in ms.binds.get(expr.attr, ()):
                        found.update(self._binder_types(ms, expr.attr, binder, depth))
        return found

    def _binder_types(self, scope, name, b, depth) -> dict[str, int]:
        if b[0] == "expr":
            return self.type_value(b[2], b[1], depth + 1)
        if b[0] == "from":
            ms = self.mods.get(b[1])
            out: dict[str, int] = {}
            if ms is not None:
                for binder in ms.binds.get(b[2], ()):
                    out.update(self._binder_types(ms, b[2], binder, depth + 1))
            return out
        if b[0] == "param":
            node: _Node = b[1]
            a = node.ast_node.args if node.kind == "function" else None
            if a is None:
                return {}
            params = [*a.posonlyargs, *a.args]
            offset = len(params) - len(a.defaults)
            if b[2] >= offset:
                return self.type_value(node.scope.parent, a.defaults[b[2] - offset], depth + 1)
        return {}

    def _table_values(self, scope, base, depth) -> dict[str, int]:
        """``TABLE[key]``: every type the dict literal ``TABLE`` holds as a value."""
        found: dict[str, int] = {}
        for expr, sc in self._dict_literals(scope, base, depth):
            for v in expr.values:
                found.update(self.type_value(sc, v, depth + 1))
        return found

    def _dict_literals(self, scope, base, depth) -> list[tuple[ast.Dict, _Scope]]:
        out: list[tuple[ast.Dict, _Scope]] = []
        if isinstance(base, ast.Dict):
            return [(base, scope)]
        if isinstance(base, ast.Name):
            s: _Scope | None = scope
            while s is not None:
                if s.kind != "class" and base.id in s.binds:
                    for b in s.binds[base.id]:
                        if b[0] == "expr" and isinstance(b[1], ast.Dict):
                            out.append((b[1], b[2]))
                        elif b[0] == "from":
                            ms = self.mods.get(b[1])
                            for binder in (ms.binds.get(b[2], ()) if ms else ()):
                                if binder[0] == "expr" and isinstance(binder[1], ast.Dict):
                                    out.append((binder[1], binder[2]))
                    return out
                s = s.parent
        return out

    def _call_types(self, scope, call: ast.Call, depth: int) -> dict[str, int]:
        found: dict[str, int] = {}
        f = call.func
        if isinstance(f, ast.Name) and f.id == "getattr" and len(call.args) >= 2:
            name = call.args[1]
            if (
                self._is_enum(scope, call.args[0])
                and isinstance(name, ast.Constant)
                and name.value in self.member_types
            ):
                for ty in self.member_types[name.value]:
                    found[ty] = call.lineno
            return found
        if isinstance(f, ast.Name) and f.id == "dict":
            for kw in call.keywords:
                if kw.arg in KEYS:
                    found.update(self.type_value(scope, kw.value, depth + 1))
            return found
        if isinstance(f, ast.Attribute) and f.attr == "get":
            found.update(self._table_values(scope, f.value, depth))
        for node in self._builder(scope, f):
            found.update(self.type_value(node.scope, node.returns[0], depth + 1))
        return found

    def _builder(self, scope, func) -> list[_Node]:
        """The project functions ``func`` can be that END IN ONE ``return``. Such a function builds
        or names a value; one that picks among several by its arguments is not read, because
        reading every branch would call every type it can pick produced."""
        out = []
        for b in self.resolve(scope, func):
            if b[0] == "fn":
                node = self.nodes.get(b[1])
                if node is not None and node.kind == "function" and len(node.returns) == 1:
                    out.append(node)
        return out

    def dict_value(self, scope, expr, depth: int = 0) -> dict[str, int]:
        """The types of the ``event_type`` entry of the dict ``expr`` is or names."""
        found: dict[str, int] = {}
        if depth > _DEPTH:
            return found
        if isinstance(expr, ast.Dict):
            for key, value in zip(expr.keys, expr.values):
                if isinstance(key, ast.Constant) and key.value in KEYS:
                    found.update(self.type_value(scope, value, depth + 1))
        elif (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "dict"
        ):
            found.update(self._call_types(scope, expr, depth))
        elif isinstance(expr, ast.Name):
            s: _Scope | None = scope
            while s is not None:
                if s.kind != "class" and expr.id in s.binds:
                    for b in s.binds[expr.id]:
                        if b[0] == "expr":
                            found.update(self.dict_value(b[2], b[1], depth + 1))
                        elif b[0] == "setkey":
                            found.update(self.type_value(b[2], b[1], depth + 1))
                    break
                s = s.parent
        elif isinstance(expr, ast.Call):
            for node in self._builder(scope, expr.func):
                found.update(self.dict_value(node.scope, node.returns[0], depth + 1))
        return found

    # -- parameters that reach a sink ----------------------------------------------------------------
    def _sink_of(self, binding: tuple) -> tuple[Sink | None, _Node | None, bool]:
        """(a primitive sink, or the project function whose parameters flow, and whether the call
        is bound, i.e. ``self``/``cls`` is not among the arguments)."""
        kind = binding[0]
        if kind == "ext":
            return EVENT_SINKS.get(binding[1].removesuffix("()")), None, False
        if kind == "fn":
            q = binding[1].replace(":", ".")
            if q in EVENT_SINKS:
                return EVENT_SINKS[q], None, binding[2]
            return None, self.nodes.get(binding[1]), binding[2]
        if kind == "cls":
            q = binding[1].replace(":", ".")
            if q in EVENT_SINKS:
                return EVENT_SINKS[q], None, True
            for k in self.mro(binding[1]):
                init = self.classes[k].scope.binds.get("__init__")
                if init:
                    fn = next((self.nodes.get(b[1]) for b in init if b[0] == "fn"), None)
                    return None, fn, True
        return None, None, False

    def _positions(self, call: _Call, sink: Sink | None, fn: _Node | None, bound: bool):
        """Yield ``(kind, expr)``: the argument expressions of ``call`` that arrive at a sink
        position or at a parameter already known to reach one."""
        if sink is not None:
            if sink.arg is not None and sink.arg < len(call.args):
                yield sink.kind, call.args[sink.arg]
            for kw in call.keywords:
                if kw.arg in sink.kw:
                    yield sink.kind, kw.value
            return
        if fn is None:
            return
        params = fn.params[1:] if bound else fn.params
        for i, arg in enumerate(call.args):
            if i < len(params):
                p = params[i]
                if p in fn.type_params:
                    yield "type", arg
                if p in fn.dict_params:
                    yield "dict", arg
        for kw in call.keywords:
            if kw.arg in fn.type_params:
                yield "type", kw.value
            if kw.arg in fn.dict_params:
                yield "dict", kw.value

    def _param_names(self, node: _Node, expr, kind: str) -> tuple[set[str], set[str]]:
        """``(type parameters, dict parameters)`` of ``node`` that the value ``expr`` is made of: the
        shape ``type_value`` / ``dict_value`` read, with a parameter standing where a type is."""
        types: set[str] = set()
        dicts: set[str] = set()

        def add(t: set[str], d: set[str]) -> None:
            types.update(t)
            dicts.update(d)

        if isinstance(expr, ast.Name):
            if expr.id in node.params:
                (types if kind == "type" else dicts).add(expr.id)
            else:  # a local that holds a parameter, or a dict with the parameter as its type
                for b in node.scope.binds.get(expr.id, ()):
                    if b[0] == "expr":
                        add(*self._param_names(node, b[1], kind))
                    elif b[0] == "setkey":
                        add(*self._param_names(node, b[1], "type"))
        elif isinstance(expr, ast.Attribute) and expr.attr == "value":
            add(*self._param_names(node, expr.value, kind))
        elif isinstance(expr, ast.IfExp):
            add(*self._param_names(node, expr.body, kind))
            add(*self._param_names(node, expr.orelse, kind))
        elif isinstance(expr, ast.BoolOp):
            for v in expr.values:
                add(*self._param_names(node, v, kind))
        elif isinstance(expr, ast.Dict) and kind == "dict":
            for key, value in zip(expr.keys, expr.values):
                if isinstance(key, ast.Constant) and key.value in KEYS:
                    add(*self._param_names(node, value, "type"))
        elif (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "dict"
            and kind == "dict"
        ):
            for kw in expr.keywords:
                if kw.arg in KEYS:
                    add(*self._param_names(node, kw.value, "type"))
        return types, dicts

    def _flow(self) -> None:
        pairs: list[tuple[_Call, Sink | None, _Node | None, bool]] = []
        for call in (c for n in self.nodes.values() for c in n.calls):
            for b in call.callee:
                sink, fn, bound = self._sink_of(b)
                if sink is not None or fn is not None:
                    pairs.append((call, sink, fn, bound))
        changed = True
        while changed:
            changed = False
            for call, sink, fn, bound in pairs:
                for kind, expr in self._positions(call, sink, fn, bound):
                    types, dicts = self._param_names(call.node, expr, kind)
                    if not types <= call.node.type_params or not dicts <= call.node.dict_params:
                        call.node.type_params |= types
                        call.node.dict_params |= dicts
                        changed = True
        for call, sink, fn, bound in pairs:
            for kind, expr in self._positions(call, sink, fn, bound):
                found = (
                    self.type_value(call.scope, expr)
                    if kind == "type"
                    else self.dict_value(call.scope, expr)
                )
                for t, line in found.items():
                    call.node.emits.setdefault(t, line or call.line)
        # An INSERT that binds a registered type with ``?``. (A type quoted in the SQL text is read
        # where the string is, by the walker.)
        for node in self.nodes.values():
            for call in node.calls:
                self._insert_bound(node, call)

    def _insert_bound(self, node: _Node, call: _Call) -> None:
        if not call.args or not isinstance(call.args[0], ast.Constant):
            return
        sql = call.args[0].value
        if not isinstance(sql, str) or not _SQL_INSERT.search(sql):
            return
        for arg in call.args[1:]:
            seq = arg
            if isinstance(arg, ast.Name):
                seq = next((b[1] for b in call.scope.binds.get(arg.id, ()) if b[0] == "expr"), arg)
            elts = seq.elts if isinstance(seq, (ast.Tuple, ast.List)) else [seq]
            for e in elts:
                for t, line in self.type_value(call.scope, e).items():
                    node.emits.setdefault(t, line or call.line)


class _Walker:
    """Pass 2 for one node: the edges it adds, the calls it makes."""

    def __init__(self, program: Program, node: _Node):
        self.p = program
        self.node = node
        self.scope: _Scope = node.scope

    def run(self) -> None:
        self.block(self.node.body)

    def block(self, stmts) -> None:
        for s in _flatten(stmts):
            self.stmt(s)

    # -- edges ----------------------------------------------------------------------------------------
    def touch(self, bindings: frozenset) -> None:
        for b in bindings:
            if b[0] in ("fn", "cls", "var"):
                self.node.refs.add(b[1])

    def import_edges(self, mod: str | None) -> None:
        if not mod:
            return
        parts = mod.split(".")
        for i in range(1, len(parts) + 1):
            name = ".".join(parts[:i])
            if name in self.p.mods:
                self.node.refs.add(f"{name}:<module>")

    # -- statements -----------------------------------------------------------------------------------
    def stmt(self, s: ast.stmt) -> None:
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.definition(s)
        elif isinstance(s, ast.ClassDef):
            for d in s.decorator_list:
                self.expr(d)
            for b in s.bases:
                self.expr(b)
            for k in s.keywords:
                self.expr(k.value)
            cls = self.p.class_of.get(id(s))
            outer = self.scope
            if cls is not None:
                self.scope = cls.scope
            self.block(s.body)
            self.scope = outer
        elif isinstance(s, ast.Import):
            for a in s.names:
                self.import_edges(a.name)
        elif isinstance(s, ast.ImportFrom):
            base = self.p._abs_module(self.scope, s.level, s.module)
            self.import_edges(base)
            for a in s.names:
                if base:
                    self.import_edges(f"{base}.{a.name}")
        elif isinstance(s, ast.Expr):
            if isinstance(s.value, (ast.Constant, ast.Lambda)):
                return  # a docstring, a bare string or a lambda nothing holds
            self.expr(s.value)
        elif isinstance(s, ast.Assign):
            self.expr(s.value, bound_lambda=isinstance(s.value, ast.Lambda))
            for t in s.targets:
                self.target(t)
        elif isinstance(s, ast.AnnAssign):
            if s.value is not None:
                self.expr(s.value, bound_lambda=isinstance(s.value, ast.Lambda))
            self.target(s.target)
        elif isinstance(s, ast.AugAssign):
            self.expr(s.value)
            self.target(s.target)
        elif isinstance(s, ast.If):
            self.expr(s.test)
            self.block(s.body)
            self.block(s.orelse)
        elif isinstance(s, (ast.For, ast.AsyncFor)):
            self.expr(s.iter)
            self.block(s.body)
            self.block(s.orelse)
        elif isinstance(s, ast.While):
            self.expr(s.test)
            self.block(s.body)
            self.block(s.orelse)
        elif isinstance(s, (ast.With, ast.AsyncWith)):
            for item in s.items:
                self.expr(item.context_expr)
            self.block(s.body)
        elif isinstance(s, ast.Try) or s.__class__.__name__ == "TryStar":
            self.block(s.body)
            for h in s.handlers:
                if h.type is not None:
                    self.expr(h.type)
                self.block(h.body)
            self.block(s.orelse)
            self.block(s.finalbody)
        elif isinstance(s, ast.Match):
            self.expr(s.subject)
            for case in s.cases:
                self.block(case.body)
        elif isinstance(s, ast.Return):
            if s.value is not None:
                self.expr(s.value)
        elif isinstance(s, ast.Raise):
            if s.exc is not None:
                self.expr(s.exc)
        elif isinstance(s, ast.Assert):
            self.expr(s.test)
        elif isinstance(s, ast.Delete):
            pass

    def target(self, t: ast.expr) -> None:
        if isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                self.target(e)
        elif isinstance(t, ast.Attribute):
            self.expr(t.value)
        elif isinstance(t, ast.Subscript):
            self.expr(t.value)
            self.expr(t.slice)
        elif isinstance(t, ast.Starred):
            self.target(t.value)

    def definition(self, s) -> None:
        """A ``def`` runs its decorators and defaults now; its body, when it is called."""
        for d in s.decorator_list:
            self.expr(d)
        for default in (*s.args.defaults, *[d for d in s.args.kw_defaults if d is not None]):
            self.expr(default)
        fn = self.p.fn_of.get(id(s))
        if fn is None:
            return
        for d in s.decorator_list:
            head = d.func if isinstance(d, ast.Call) else d
            for b in self.p.resolve(self.scope, head):
                registers = b[0] in ("fn", "cls", "inst") or (
                    b[0] == "ext" and re.search(r"\.[A-Z]\w*\(\)", b[1]) is not None
                )
                if registers:
                    self.node.refs.add(fn.key)

    # -- expressions ----------------------------------------------------------------------------------
    def expr(self, e: ast.expr, bound_lambda: bool = False) -> None:
        if e is None:
            return
        if isinstance(e, ast.Name):
            self.touch(self.p.resolve(self.scope, e))
        elif isinstance(e, ast.Attribute):
            self.touch(self.p.resolve(self.scope, e))
            root = e.value
            while isinstance(root, ast.Attribute):
                root = root.value
            if not isinstance(root, ast.Name):
                self.expr(root)
            else:
                self.touch(self.p.resolve(self.scope, root))
        elif isinstance(e, ast.Call):
            self.call(e)
        elif isinstance(e, ast.Lambda):
            lam = self.p.lambda_of.get(id(e))
            fresh = lam is None
            if fresh:
                self.p._declare_lambdas(self.scope, e, self.node.module, [], bound=False)
                lam = self.p.lambda_of[id(e)]
            if not bound_lambda:
                self.node.refs.add(lam.key)
            if fresh:
                _Walker(self.p, lam).run()
        elif isinstance(e, ast.Constant):
            if isinstance(e.value, str) and _SQL_INSERT.search(e.value):
                for ty in self.p.types:
                    if f"'{ty}'" in e.value:
                        self.node.emits.setdefault(ty, e.lineno)
            return
        elif isinstance(e, ast.JoinedStr):
            for v in e.values:
                if isinstance(v, ast.FormattedValue):
                    self.expr(v.value)
        else:
            for child in ast.iter_child_nodes(e):
                if isinstance(child, ast.expr):
                    self.expr(child)
                elif isinstance(child, ast.comprehension):
                    self.expr(child.iter)
                    for cond in child.ifs:
                        self.expr(cond)
                elif isinstance(child, ast.keyword):
                    self.expr(child.value)

    def call(self, c: ast.Call) -> None:
        callee = self.p.resolve(self.scope, c.func)
        self.touch(callee)
        args, keywords = list(c.args), list(c.keywords)
        partial = any(
            b[0] == "ext" and b[1].removesuffix("()") == "functools.partial" for b in callee
        )
        if partial and args:
            callee = self.p.resolve(self.scope, args[0])
            args = args[1:]
        for b in callee:
            if b[0] == "ext" and b[1] in ("importlib.import_module", "importlib.import_module()"):
                if args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
                    self.import_edges(args[0].value)
        self.node.calls.append(_Call(self.node, callee, args, keywords, c.lineno, self.scope))
        if not isinstance(c.func, ast.Name):
            self.expr(c.func)
        for a in c.args:
            self.expr(a)
        for k in c.keywords:
            self.expr(k.value)


# ---------------------------------------------------------------------------------------------------
# Entry points and liveness
# ---------------------------------------------------------------------------------------------------

_RUNNER_FILE = re.compile(
    r"^(\.github/.+\.(ya?ml)|canonical/policies/.+\.ya?ml|Makefile|hooks/.+|pyproject\.toml)$"
)


def console_scripts(files: dict[str, str]) -> list[tuple[str, str]]:
    """``(module, function path)`` for each console and gui script of ``pyproject.toml``."""
    text = files.get("pyproject.toml")
    if not text:
        return []
    try:
        project = tomllib.loads(text).get("project", {})
    except tomllib.TOMLDecodeError:
        return []
    targets = [*project.get("scripts", {}).values(), *project.get("gui-scripts", {}).values()]
    for group in project.get("entry-points", {}).values():
        targets.extend(group.values())
    out = []
    for t in targets:
        if ":" in t:
            mod, _, fn = t.partition(":")
            out.append((mod.strip(), fn.strip().split("[")[0].strip()))
    return out


def run_modules(files: dict[str, str], extra: Iterable[str] = ()) -> set[str]:
    """The modules something outside the program starts as a program."""
    from core.gates import python_inventory as inv

    roots = {*inv.USER_ENTRY_ROOTS, *inv.TOOLING_ENTRY_ROOTS, *extra}
    for path, text in files.items():
        if path.endswith(".py") or not _RUNNER_FILE.match(path):
            continue
        for target in inv.embedded_targets(text):
            if target.startswith(("scripts/", "docs/", "tests/", "templates/")):
                continue
            roots.add(module_name(target) if target.endswith(inv.PY_SUFFIXES) else target)
    return roots


def live_nodes(
    program: Program, files: dict[str, str], extra_roots: Iterable[str] = ()
) -> set[str]:
    """Keys of every node that something which runs reaches."""
    from core.gates import python_inventory as inv

    tracked_py = {p for p in files if p.endswith(".py") and is_production(p)}
    live: set[str] = set()
    queue: list[str] = []
    launched: set[str] = set()

    def reach(key: str) -> None:
        if key not in live and key in program.nodes:
            live.add(key)
            queue.append(key)

    def reach_module(mod: str, main: bool) -> None:
        parts = mod.split(".")
        for i in range(1, len(parts) + 1):
            reach(f"{'.'.join(parts[:i])}:<module>")
        if main:
            reach(f"{mod}:<main>")

    def run_target(name: str) -> None:
        for candidate in (name, f"{name}.__main__"):
            if candidate in program.mods:
                reach_module(candidate, True)

    for name in run_modules(files, extra_roots):
        run_target(name)
    for mod, fn in console_scripts(files):
        reach_module(mod, False)
        for key in (f"{mod}:{fn}", f"{mod}:{fn.split('.')[-1]}"):
            reach(key)
    while queue:
        key = queue.pop()
        node = program.nodes[key]
        if node.kind == "class":
            for k in program.mro(key):
                reach(k)
                cls = program.classes[k]
                framework = program._external_base(k)
                for name, binders in cls.scope.binds.items():
                    dunder = name.startswith("__") and name.endswith("__")
                    if dunder or framework:
                        for b in binders:
                            if b[0] == "fn":
                                reach(b[1])
        for ref in node.refs:
            reach(ref)
        if node.kind in ("module", "main") and node.module not in launched:
            launched.add(node.module)
            try:
                facts = inv.file_facts(
                    program.sources[node.module], node.module, program.is_pkg[node.module]
                )
                targets = inv.launch_targets(program.paths[node.module], facts, tracked_py)
            except Exception:
                targets = set()
            for t in targets:
                run_target(module_name(t))
    return live


def producers_of(
    files: dict[str, str],
    types: set[str],
    members: dict[str, list[str]],
    extra_roots: Iterable[str] = (),
) -> tuple[dict[str, set[str]], Program, set[str]]:
    program = Program(files, types, members)
    live = live_nodes(program, files, extra_roots)
    out: dict[str, set[str]] = defaultdict(set)
    for key in live:
        node = program.nodes[key]
        for t, line in node.emits.items():
            out[t].add(f"{node.path}:{line}")
    return out, program, live


def used_symbols(program: Program, live: set[str]) -> set[str]:
    used: set[str] = set()
    for key in live:
        used |= program.nodes[key].refs
    return used


def symbol_key(path: str, symbol: str) -> str:
    return f"{module_name(path)}:{symbol}"
