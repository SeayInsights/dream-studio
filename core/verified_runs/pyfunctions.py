"""Python functions as the harness sees them: extracted, normalized, fingerprinted and diffed (work orders d0a24eaf, f4b0cb94).

SCOPE. Module-level functions and methods (including methods of nested classes) are the unit. A function defined inside
another function is part of the outer one. Python only: a changed file in any other language is reported by name as
not analysed, and the analysis is UNVERIFIED for it, never a pass.

NORMALIZATION. Two functions are the *same* when their normalized trees are equal. Normalization drops what does not
change behavior and keeps what does:
  dropped  - the function's name, its docstring, annotations, comments and layout (the parser never sees them), and
             the names of its parameters and local variables (renamed ``v0, v1`` in order of first use);
  kept     - operations, constants, control flow, decorators, the names of globals, attributes and called functions.
A copy with a renamed local, a new docstring or different formatting matches; a copy with ``+`` changed to ``-``, or a
different constant, does not. That is exact matching only. ``similarity`` is a separate, weaker signal (shared runs of
node types) used to surface near copies, always reported as a candidate with its score and never as a match.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import io
import subprocess
import tokenize
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from core.verified_runs.isolation import Capture, RunWorkspace, _git_env

GRAM = 3
SUPPORTED_SUFFIXES = (".py",)
# What a file the parser cannot take in raises: a syntax error, a null byte, or an expression nested or chained
# deeper than the parser's recursion limit (a provider can write one on purpose).
UNREADABLE_SOURCE = (SyntaxError, ValueError, RecursionError, MemoryError)


def source_encoding(data: bytes) -> str:
    """The encoding Python itself would read ``data`` in: a ``# -*- coding: -*-`` cookie, a byte-order mark, or UTF-8."""
    try:
        return tokenize.detect_encoding(io.BytesIO(data).readline)[0]
    except (SyntaxError, LookupError):
        return "utf-8"


def decode_source(data: bytes) -> str:
    """Python source bytes as text, the way the interpreter decodes them, never raising.

    A file with a latin-1 cookie is read as latin-1, and a UTF-8 byte-order mark is dropped (left in, it makes
    ``ast.parse`` refuse a file Python imports). Bytes that are not valid in the encoding the file names are replaced.
    """
    try:
        return data.decode(source_encoding(data))
    except (UnicodeDecodeError, LookupError):
        return data.decode("utf-8-sig", errors="replace")


def read_source(path: Path) -> tuple[str, str]:
    """``(text, encoding)`` of a Python file: its text with ``\\n`` newlines, as ``read_text`` gives it, and the
    encoding to write a changed copy back in."""
    data = Path(path).read_bytes()
    text = decode_source(data).replace("\r\n", "\n").replace("\r", "\n")
    return text, source_encoding(data)


@dataclass(frozen=True)
class FunctionInfo:
    path: str
    qualname: str
    lineno: int
    end_lineno: int
    params: tuple[str, ...]
    full_hash: str  # the function as written, docstring included, locals as named
    body_hash: str  # docstring removed, locals as named
    fingerprint: str  # normalized: see the module docstring
    nodes: int
    grams: tuple[tuple[str, int], ...] = field(compare=False, default=())

    @property
    def key(self) -> tuple[str, str]:
        return (self.path, self.qualname)

    def gram_counter(self) -> Counter[str]:
        return Counter(dict(self.grams))


def _is_docstring(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _strip_docstring(node: ast.AST) -> None:
    body = getattr(node, "body", None)
    if isinstance(body, list) and body and _is_docstring(body[0]):
        del body[0]
        if not body:
            body.append(ast.Pass())


def _bound_names(fn: ast.AST) -> set[str]:
    bound: set[str] = set()
    declared_outer: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.alias):
            bound.add((node.asname or node.name).split(".")[0])
        elif (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node is not fn
        ):
            bound.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            declared_outer.update(node.names)
        elif isinstance(node, ast.MatchAs) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchStar) and node.name:
            bound.add(node.name)
    return bound - declared_outer


class _Normalizer(ast.NodeTransformer):
    def __init__(self, bound: set[str]):
        self.bound = bound
        self.names: dict[str, str] = {}

    def _rename(self, ident: str) -> str:
        if ident not in self.bound:
            return ident
        return self.names.setdefault(ident, f"v{len(self.names)}")

    def visit_Name(self, node: ast.Name) -> ast.AST:
        node.id = self._rename(node.id)
        return node

    def visit_arg(self, node: ast.arg) -> ast.AST:
        node.arg = self._rename(node.arg)
        node.annotation = None
        return node

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.AST:
        if node.name:
            node.name = self._rename(node.name)
        self.generic_visit(node)
        return node

    def visit_alias(self, node: ast.alias) -> ast.AST:
        if node.asname:
            node.asname = self._rename(node.asname)
        elif node.name.split(".")[0] in self.bound:
            node.asname = self._rename(node.name.split(".")[0])
        return node

    def _def(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
        node.returns = None
        _strip_docstring(node)
        node.name = self._rename(node.name)
        self.generic_visit(node)
        return node

    visit_FunctionDef = _def
    visit_AsyncFunctionDef = _def

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        _strip_docstring(node)
        node.name = self._rename(node.name)
        self.generic_visit(node)
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        if node.value is None:
            return ast.Pass()
        return self.visit(ast.Assign(targets=[node.target], value=node.value, lineno=node.lineno))

    def visit_MatchAs(self, node: ast.MatchAs) -> ast.AST:
        if node.name:
            node.name = self._rename(node.name)
        self.generic_visit(node)
        return node


def normalize(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
    """A copy of the function with its name, docstring, annotations and local names removed. See the module docstring."""
    tree = copy.deepcopy(fn)
    normalizer = _Normalizer(_bound_names(fn))
    tree = normalizer.visit(tree)
    tree.name = "_"
    return ast.fix_missing_locations(tree)


def _dump(node: ast.AST) -> str:
    return ast.dump(node, annotate_fields=True, include_attributes=False)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _grams(tree: ast.AST) -> tuple[int, tuple[tuple[str, int], ...]]:
    kinds = [type(n).__name__ for n in ast.walk(tree)]
    counts: Counter[str] = Counter("|".join(w) for w in zip(*(kinds[k:] for k in range(GRAM))))
    return len(kinds), tuple(sorted(counts.items()))


def _info(path: str, qualname: str, fn: ast.FunctionDef | ast.AsyncFunctionDef) -> FunctionInfo:
    without_doc = copy.deepcopy(fn)
    _strip_docstring(without_doc)
    norm = normalize(fn)
    nodes, grams = _grams(norm)
    params = tuple(a.arg for a in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs])
    return FunctionInfo(
        path=path,
        qualname=qualname,
        lineno=fn.lineno,
        end_lineno=fn.end_lineno or fn.lineno,
        params=params,
        full_hash=_digest(_dump(fn)),
        body_hash=_digest(_dump(without_doc)),
        fingerprint=_digest(_dump(norm)),
        nodes=nodes,
        grams=grams,
    )


OCCURRENCE = "#"


def split_occurrence(qualname: str) -> tuple[str, int]:
    """``("Cls.calc", 2)`` for ``"Cls.calc#2"``; the first definition of a name is occurrence 1 and has no suffix."""
    base, sep, number = qualname.rpartition(OCCURRENCE)
    if sep and number.isdigit() and int(number) >= 2:
        return base, int(number)
    return qualname, 1


def _lambda_function(name: str, stmt: ast.stmt, value: ast.Lambda) -> ast.FunctionDef:
    """``name = lambda ...`` read as the function it is, so its logic is analysed like any other."""
    fn = ast.FunctionDef(
        name=name,
        args=value.args,
        body=[ast.Return(value=value.body)],
        decorator_list=[],
        returns=None,
        type_comment=None,
        type_params=[],
    )
    ast.copy_location(fn, stmt)
    fn.end_lineno = stmt.end_lineno
    return ast.fix_missing_locations(fn)


def extract_functions(source: str, path: str) -> dict[str, FunctionInfo]:
    """Module-level functions and methods in ``source``, keyed by qualified name. Raises SyntaxError if it does not parse.

    A name defined more than once in the same scope (a property getter and its setter, ``singledispatch``
    implementations, the two arms of an ``if``) has every definition: the first under the plain name, the rest as
    ``name#2``, ``name#3``. A name bound to a lambda is a function too. Statements at module level that are not
    definitions are not functions and are not analysed (see the module docstring).
    """
    tree = ast.parse(source)
    found: dict[str, FunctionInfo] = {}

    def add(qual: str, stmt: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        key, n = qual, 1
        while key in found:
            n += 1
            key = f"{qual}{OCCURRENCE}{n}"
        found[key] = _info(path, key, stmt)

    def visit(body: Iterable[ast.stmt], prefix: str) -> None:
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                add(prefix + stmt.name, stmt)
            elif (
                isinstance(stmt, (ast.Assign, ast.AnnAssign))
                and isinstance(stmt.value, ast.Lambda)
                and len(targets := stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target])
                == 1
                and isinstance(targets[0], ast.Name)
            ):
                add(prefix + targets[0].id, _lambda_function(targets[0].id, stmt, stmt.value))
            elif isinstance(stmt, ast.ClassDef):
                visit(stmt.body, f"{prefix}{stmt.name}.")
            else:
                # Any other compound statement (if, try, try-star, with, for, while, their async
                # forms, match): its nested statements are found from the tree, not from a list of
                # statement types that would miss the next one Python adds.
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, ast.stmt):
                        visit([child], prefix)
                    elif isinstance(child, (ast.ExceptHandler, ast.match_case)):
                        visit(child.body, prefix)

    visit(tree.body, "")
    return found


def similarity(a: FunctionInfo, b: FunctionInfo) -> float:
    """Weighted Jaccard of the two functions' runs of node types: 1.0 identical structure, 0.0 nothing shared."""
    left, right = a.gram_counter(), b.gram_counter()
    keys = left.keys() | right.keys()
    union = sum(max(left[k], right[k]) for k in keys)
    if not union:
        return 0.0
    return sum(min(left[k], right[k]) for k in keys) / union


# ---- before and after ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rename:
    before: FunctionInfo
    after: FunctionInfo


@dataclass(frozen=True)
class Changed:
    before: FunctionInfo
    after: FunctionInfo
    docs_only: bool  # the only difference is the docstring


@dataclass
class NativeChanges:
    """Function changes in the files ``ds-rs`` reads (JavaScript, TypeScript, Rust; see ``native``).

    They are kept apart from the Python ones on purpose. A new or changed function in ``ChangeSet.added`` and
    ``ChangeSet.changed`` needs a pytest-backed behavior contract, which means nothing for another language, so these
    feed the change-analysis gate, the claim review and the duplicate check (against functions of their own language
    family, see ``duplicates``), and nothing else.
    """

    added: list[FunctionInfo] = field(default_factory=list)
    changed: list[Changed] = field(default_factory=list)
    removed: list[FunctionInfo] = field(default_factory=list)
    renamed: list[Rename] = field(default_factory=list)


@dataclass
class ChangeSet:
    added: list[FunctionInfo] = field(default_factory=list)
    changed: list[Changed] = field(default_factory=list)
    removed: list[FunctionInfo] = field(default_factory=list)
    renamed: list[Rename] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)  # changed files in a language not analysed
    unparsable: list[str] = field(
        default_factory=list
    )  # changed files (Python, or a language ds-rs reads) that do not parse after the change
    native: NativeChanges = field(default_factory=NativeChanges)

    @property
    def verified(self) -> bool:
        """False when any changed file could not be analysed: the analysis is UNVERIFIED for those files."""
        return not self.unsupported and not self.unparsable

    def names(self, kinds: Iterable[str] = ("added", "changed", "renamed")) -> set[str]:
        out: set[str] = set()
        for kind in kinds:
            for item in [*getattr(self, kind), *getattr(self.native, kind)]:
                info = item.after if hasattr(item, "after") else item
                out.add(f"{info.path}::{info.qualname}")
        return out


def diff_functions(
    before: dict[str, dict[str, FunctionInfo]], after: dict[str, dict[str, FunctionInfo]]
) -> ChangeSet:
    """Compare per-file function maps (path -> qualname -> info). A rename is a removed and an added function whose
    normalized bodies are identical; it is reported once, as a rename, not as an add and a removal.
    """
    result = ChangeSet()
    removed: list[FunctionInfo] = []
    added: list[FunctionInfo] = []
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path, {}), after.get(path, {})
        for qual in sorted(old.keys() | new.keys()):
            if qual in old and qual in new:
                if old[qual].full_hash != new[qual].full_hash:
                    docs_only = old[qual].body_hash == new[qual].body_hash
                    result.changed.append(Changed(old[qual], new[qual], docs_only))
            elif qual in new:
                added.append(new[qual])
            else:
                removed.append(old[qual])
    pool = list(removed)
    for item in added:
        match = next((r for r in pool if r.fingerprint == item.fingerprint), None)
        if match is not None:
            pool.remove(match)
            result.renamed.append(Rename(match, item))
        else:
            result.added.append(item)
    result.removed = pool
    return result


def _show(workspace: RunWorkspace, commit: str, rel: str) -> str | None:
    done = subprocess.run(
        ["git", "show", f"{commit}:{rel}"],
        cwd=str(workspace.path),
        capture_output=True,
        env=_git_env(),
    )
    return decode_source(done.stdout) if done.returncode == 0 else None


def analyze_capture(
    workspace: RunWorkspace, cap: Capture, ignore_paths: Iterable[str] = ()
) -> ChangeSet:
    """Function-level changes between the run's base commit and what it left, for the changed Python files.

    ``ignore_paths`` are files the harness asked the provider to write (a contract file); they are data for the
    harness, not code the run delivers, so they are not reported as an unanalysed language.
    """
    ignored = set(ignore_paths)
    before: dict[str, dict[str, FunctionInfo]] = {}
    after: dict[str, dict[str, FunctionInfo]] = {}
    unsupported: list[str] = []
    unparsable: list[str] = []
    native_changes = NativeChanges()
    for rel in cap.changed_files:
        if rel in ignored:
            continue
        if not rel.endswith(SUPPORTED_SUFFIXES):
            if not _analyse_natively(workspace, cap, rel, native_changes, unparsable):
                unsupported.append(rel)
            continue
        old_src, new_src = _show(workspace, workspace.base_commit, rel), _show(
            workspace, cap.commit, rel
        )
        try:
            before[rel] = extract_functions(old_src, rel) if old_src is not None else {}
        except UNREADABLE_SOURCE:
            before[rel] = {}  # it did not parse before either; nothing to compare against
        try:
            after[rel] = extract_functions(new_src, rel) if new_src is not None else {}
        except UNREADABLE_SOURCE:
            unparsable.append(rel)
            after[rel] = {}
    result = diff_functions(before, after)
    # A file that no longer parses has no functions after, which would read as every function removed.
    result.removed = [r for r in result.removed if r.path not in unparsable]
    result.unsupported, result.unparsable = unsupported, unparsable
    result.native = native_changes
    return result


def _analyse_natively(
    workspace: RunWorkspace, cap: Capture, rel: str, into: NativeChanges, unparsable: list[str]
) -> bool:
    """Analyse a file in a language ``ds-rs`` reads. False when it cannot be (no binary, or another language)."""
    from core.verified_runs import native  # imported here: ``native`` imports this module

    if not (native.handles(rel) and native.available()):
        return False
    added, changed, removed, renamed, problem = native.diff_source(
        rel, _show(workspace, workspace.base_commit, rel), _show(workspace, cap.commit, rel)
    )
    if problem is not None:
        unparsable.append(rel)
        return True
    into.added.extend(added)
    into.changed.extend(changed)
    into.removed.extend(removed)
    into.renamed.extend(renamed)
    return True


# ---- what the agent said it did, against what it did -----------------------------------------------------------


@dataclass(frozen=True)
class ClaimReview:
    claimed_not_in_diff: tuple[str, ...]
    changed_not_claimed: tuple[str, ...]
    tested_claims: tuple[tuple[str, str], ...]  # (function, claim_only | covered_by_check)
    unsupported_files: tuple[str, ...]
    unparsable_files: tuple[str, ...]

    @property
    def analysis_status(self) -> str:
        return "UNVERIFIED" if self.unsupported_files or self.unparsable_files else "ANALYSED"


def review_claims(
    claimed: Iterable[dict[str, str]],
    changes: ChangeSet,
    passing_checks: dict[str, str] | None = None,
) -> ClaimReview:
    """Compare claimed function changes with the diff.

    ``claimed`` items are ``{"function": "path::qualname", "kind": "changed" | "tested", "check_id": optional}``.
    A claim of ``tested`` is a claim; it counts as covered only when it names a check Dream Studio ran that passed.
    ``passing_checks`` maps such check ids to the function they cover, as recorded by the check runner.
    """
    claims = list(claimed)
    in_diff = changes.names(("added", "changed", "renamed", "removed"))
    in_diff |= {f"{r.path}::{r.qualname}" for r in changes.removed}
    said_changed = {c["function"] for c in claims if c.get("kind", "changed") == "changed"}
    tested: list[tuple[str, str]] = []
    for claim in claims:
        if claim.get("kind") == "tested":
            check = claim.get("check_id")
            covered = bool(check) and (passing_checks or {}).get(check) == claim["function"]
            tested.append((claim["function"], "covered_by_check" if covered else "claim_only"))
    return ClaimReview(
        claimed_not_in_diff=tuple(sorted(said_changed - in_diff)),
        changed_not_claimed=tuple(sorted(changes.names() - said_changed)),
        tested_claims=tuple(sorted(tested)),
        unsupported_files=tuple(changes.unsupported),
        unparsable_files=tuple(changes.unparsable),
    )


def source_of(path: Path) -> dict[str, FunctionInfo]:
    """Functions of one file on disk, for callers that have a path and not a commit."""
    return extract_functions(read_source(Path(path))[0], str(path))
