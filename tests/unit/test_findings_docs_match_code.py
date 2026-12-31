"""A document that names a function as live names one the code still defines (DEF-78).

The security contracts, the pack capability contract and the improvement model said findings are
`finding.recorded` events written by `core.findings.record_finding`, that the learning loop is
wired into `end_session()`, and that lessons are inserted via `insert_lesson()`. Each of those
functions had no caller, or no longer existed, and the documents went on describing a store and
a wiring no code provides.

A claim that code does something is checkable: a backticked call (`name()`) or a dotted code
path (`core.pkg.module.name`) in these documents has to resolve to a definition in a tracked,
non-test Python file. A removed function that a document still wants to mention is written without
the call form (``end_session``, not ``end_session()``), which says "named", not "callable".

Defined is not live. A paragraph that says a function runs, is called, is wired or is handed
something (`run_session_end_analyzers()` "runs from the detached worker on-session-end hands the
session ids to") is checked against a real reference to it: a name or attribute use outside its own
definition in tracked non-test code. Re-exports and `__all__` strings are not references. A
function nothing references may still be named in such a paragraph, but only by one that says so
("no caller", "nothing calls it").

A claim that "no function writes `<table>` rows" is checked against the code too: it is refused
while a tracked non-test file has an `INSERT INTO <table>`, and the claim is written as "finding
rows" (what is true) when only another kind of row is written.
"""

from __future__ import annotations

import ast
import collections
import functools
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

#: The documents whose claims about code are checked here.
DOCS = (
    "docs/architecture/improvement-model.md",
    "docs/contracts/pack-capability-contract.md",
    "docs/contracts/security-review-report-artifact-contract.md",
    "docs/contracts/security-review-tier0-work-order-template.md",
    "docs/contracts/security-review-tier0-work-order.sample.yaml",
    "docs/contracts/file-structure-authority-policy.md",
    "interfaces/cli/lesson_queue.py",
)

_CALL = re.compile(r"`((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*)\(\)`")
_DOTTED = re.compile(r"`((?:core|interfaces|projections|integrations|canonical)(?:\.\w+)+)`")


#: A paragraph that says a function is live, by one of these verbs, next to a backticked call.
_LIVE_CLAIM = re.compile(
    r"\b(?:runs?|ran|running|called|calls|invoked|invokes|wired|wiring|hands?|executes?)\b",
    re.IGNORECASE,
)
#: A sentence that says of a function that it is not live. It excuses that function only when
#: the same sentence names it: a "no caller" about some other function excuses nothing.
_ABSENCE = re.compile(
    r"\bno\s+(?:caller|code\s+calls|code\s+runs)|nothing(?:\s+in\s+this\s+repository)?\s+"
    r"(?:runs|calls|invokes|references)|\bnot\s+called\b|\bnever\s+called\b",
    re.IGNORECASE,
)
#: A paragraph that says it is about tests excuses every function it names.
_TEST_ONLY = re.compile(r"\bfor\s+tests\b|\btest-only\b", re.IGNORECASE)
#: "no function in this repository writes `security_events` rows" / "no code ... writes `t` rows".
_NO_WRITER = re.compile(
    r"\bno\s+(?:function|code|writer)\b[^.;\n]{0,80}?\bwrites?\s+`(\w+)`\s+rows", re.IGNORECASE
)


def _tracked_python() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "*.py"], cwd=REPO, capture_output=True, check=True
    ).stdout
    return [
        p
        for p in out.decode("utf-8").split("\0")
        if p and not p.startswith(("tests/", "canonical/python-removal/")) and "/tests/" not in p
    ]


def _defined(tree: ast.AST) -> set[str]:
    """Every name a module defines or imports: functions, classes, methods, assignments."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
    return names


@functools.cache
def _definitions() -> dict[str, frozenset[str]]:
    out: dict[str, frozenset[str]] = {}
    for path in _tracked_python():
        try:
            out[path] = frozenset(
                _defined(ast.parse((REPO / path).read_text(encoding="utf-8", errors="replace")))
            )
        except (SyntaxError, ValueError, OSError):
            continue
    return out


def unresolved(text: str, defs: dict[str, frozenset[str]] | None = None) -> list[str]:
    """The backticked calls and dotted code paths in ``text`` that no tracked code defines."""
    defs = _definitions() if defs is None else defs
    anywhere = set().union(*defs.values()) if defs else set()
    missing = []
    for ref in sorted(set(_CALL.findall(text))):
        if ref.split(".")[-1] not in anywhere:
            missing.append(f"{ref}()")
    for ref in sorted(set(_DOTTED.findall(text))):
        parts = ref.split(".")
        for i in range(len(parts), 0, -1):
            base = "/".join(parts[:i])
            module = next((m for m in (f"{base}.py", f"{base}/__init__.py") if m in defs), None)
            if module:
                if i < len(parts) and parts[i] not in defs[module]:
                    missing.append(ref)
                break
        else:
            missing.append(ref)
    return missing


class _References(ast.NodeVisitor):
    """Count the uses of every name outside the definition of that same name."""

    def __init__(self) -> None:
        self.counts: collections.Counter[str] = collections.Counter()
        self._inside: list[str] = []

    def _def(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        self._inside.append(node.name)
        self.generic_visit(node)
        self._inside.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _def

    def _use(self, name: str) -> None:
        if name not in self._inside:
            self.counts[name] += 1

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._use(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            self._use(node.attr)
        self.generic_visit(node)


def references_in(source: str) -> collections.Counter[str]:
    visitor = _References()
    visitor.visit(ast.parse(source))
    return visitor.counts


@functools.cache
def _references() -> collections.Counter[str]:
    total: collections.Counter[str] = collections.Counter()
    for path in _tracked_python():
        try:
            total.update(references_in((REPO / path).read_text(encoding="utf-8", errors="replace")))
        except (SyntaxError, ValueError, OSError):
            continue
    return total


@functools.cache
def _table_writers(table: str) -> tuple[str, ...]:
    insert = re.compile(rf"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+{re.escape(table)}\b", re.IGNORECASE)
    return tuple(
        path
        for path in _tracked_python()
        if insert.search((REPO / path).read_text(encoding="utf-8", errors="replace"))
    )


def unreferenced_live_claims(text: str, references: collections.Counter[str]) -> list[str]:
    """Backticked calls in a paragraph that says they run, when no code references them.

    A function nothing references is excused only by a sentence that names it and says it is
    not live; the paragraph's other sentences do not count, because the false claim this
    exists for sat beside "it had no caller outside the tests" about a different function.
    """
    claims = []
    for paragraph in re.split(r"\n\s*\n", text):
        if not _LIVE_CLAIM.search(paragraph) or _TEST_ONLY.search(paragraph):
            continue
        sentences = re.split(r"(?<=[.!?])[*_)\"']*\s+", paragraph)
        for ref in sorted(set(_CALL.findall(paragraph))):
            if references[ref.split(".")[-1]] != 0:
                continue
            named = f"`{ref}()`"
            if not any(named in s and _ABSENCE.search(s) for s in sentences):
                claims.append(f"{ref}()")
    return sorted(set(claims))


def denied_writers(text: str, writers_of=_table_writers) -> list[str]:
    """Tables a document says no function writes, which a tracked non-test file does write."""
    return sorted({t for t in _NO_WRITER.findall(text) if writers_of(t)})


def test_the_documents_name_only_functions_and_code_paths_that_exist():
    defs = _definitions()
    assert len(defs) > 300, "the walk reached a stub, not the repository"
    problems = {}
    for doc in DOCS:
        found = unresolved((REPO / doc).read_text(encoding="utf-8"), defs)
        if found:
            problems[doc] = found
    assert not problems, f"documents name code that does not exist: {problems}"


def test_the_documents_say_a_function_runs_only_when_some_code_reaches_it():
    references = _references()
    assert len(references) > 3000, "the walk reached a stub, not the repository"
    problems = {}
    for doc in DOCS:
        found = unreferenced_live_claims((REPO / doc).read_text(encoding="utf-8"), references)
        if found:
            problems[doc] = found
    assert not problems, f"documents say code runs that nothing calls: {problems}"


def test_the_documents_do_not_deny_a_writer_the_code_has():
    problems = {}
    for doc in DOCS:
        found = denied_writers((REPO / doc).read_text(encoding="utf-8"))
        if found:
            problems[doc] = found
    assert not problems, f"documents say no function writes rows that one does: {problems}"


def test_a_function_that_only_its_definition_and_a_re_export_mention_is_not_live():
    source = (
        "from pkg import run_it\n"
        "__all__ = ['run_it']\n"
        "def run_it():\n    return run_it()\n"  # recursion is not a caller
        "run_it = None\n"
        "def other():\n    return helper()\n"
        "obj.method()\n"
        "registry = {'k': handler}\n"
    )
    refs = references_in(source)
    assert refs["run_it"] == 0, "a definition, a re-export and a self-call are not a caller"
    assert refs["helper"] == refs["method"] == refs["handler"] == 1


def test_a_run_claim_for_a_function_nothing_calls_is_found():
    refs = collections.Counter({"called_by_someone": 2})
    old = (
        "they now run off the hook path, from the detached worker `on-session-end`\n"
        "hands the session ids to: `run_session_end_analyzers()`."
    )
    assert unreferenced_live_claims(old, refs) == ["run_session_end_analyzers()"]
    assert unreferenced_live_claims("`core.mod.never_used()` is called at close", refs) == [
        "core.mod.never_used()"
    ]
    assert unreferenced_live_claims("`called_by_someone()` is called at close", refs) == []


def test_a_function_nothing_calls_may_be_named_by_a_sentence_that_says_so():
    refs = collections.Counter()
    for says in (
        "`run_it()` is defined, but it has no caller, so nothing runs it.",
        "`run_it()` is wired nowhere: nothing in this repository calls it.",
        "`run_it()` was called by the old hook and is not called now.",
        "**For tests.** `run_it()` restores the registry when it is called.",
    ):
        assert unreferenced_live_claims(says, refs) == [], says
    # Markdown emphasis closes a sentence too: the bold "nothing runs" is not this one's.
    assert unreferenced_live_claims(
        "**Status: nothing runs this loop.** `run_it()` runs.", refs
    ) == ["run_it()"]
    # A paragraph that names it without saying it runs is a mention, not a claim.
    assert unreferenced_live_claims("`run_it()` returns None.", refs) == []
    # The absence phrase excuses its own paragraph only.
    assert unreferenced_live_claims("nothing calls `a()`.\n\n`run_it()` is called.", refs) == [
        "run_it()"
    ]


def test_a_no_caller_about_another_function_does_not_excuse_a_run_claim():
    """The sentence DEF-78 shipped: `end_session` "had no caller", then "they now run" from a
    worker, in one paragraph with `run_session_end_analyzers()`, which has none either."""
    refs = collections.Counter()
    shipped = (
        "Location: `core/event_store/event_writer_sessions.py` -> `run_session_end_analyzers()`.\n"
        "The writer `end_session` that used to run them was removed (it had no caller outside the\n"
        "tests); they now run off the hook path, from the detached worker `on-session-end`\n"
        "hands the session ids to."
    )
    assert unreferenced_live_claims(shipped, refs) == ["run_session_end_analyzers()"]
    fixed = shipped + " No worker exists: nothing calls `run_session_end_analyzers()`."
    assert unreferenced_live_claims(fixed, refs) == []
    # A dotted name reads the function's own name.
    assert (
        unreferenced_live_claims("`pkg.used_fn()` is called", collections.Counter(used_fn=1)) == []
    )


def test_a_denied_writer_the_code_has_is_found():
    writers = {"security_events": ("core/projects/delta.py",)}.get
    assert denied_writers(
        "no function in this repository writes `security_events` rows", lambda t: writers(t, ())
    ) == ["security_events"]
    assert denied_writers(
        "(no code in this repository writes `security_events` rows)", lambda t: writers(t, ())
    ) == ["security_events"]
    # The true wording: finding rows, and a table nobody inserts into.
    assert (
        denied_writers(
            "no function writes finding rows to `security_events`", lambda t: writers(t, ())
        )
        == []
    )
    assert (
        denied_writers("no function writes `never_inserted` rows", lambda t: writers(t, ())) == []
    )


def test_the_writer_of_security_events_the_documents_must_not_deny_exists():
    assert "core/projects/delta.py" in _table_writers("security_events")


def test_a_removed_function_called_live_in_a_document_is_found():
    defs = _definitions()
    # Named as live by the documents when this was written; none is defined any more.
    for name in ("record_finding", "end_session", "insert_lesson", "set_finding_status"):
        assert unresolved(f"it is written by `{name}()`", defs) == [f"{name}()"], name
    assert unresolved("`core.findings.record_finding`", defs) == ["core.findings.record_finding"]
    assert unresolved("`core.findings.mutations.record_finding`", defs) == [
        "core.findings.mutations.record_finding"
    ]
    assert unresolved("`core.no_such_pkg.thing`", defs) == ["core.no_such_pkg.thing"]


def test_a_function_that_exists_and_a_removed_one_named_without_a_call_pass():
    defs = _definitions()
    assert (
        unresolved(
            "`run_session_end_analyzers()` and `core.findings.collect.collect_findings`", defs
        )
        == []
    )
    assert unresolved("`core.findings.collect_findings`", defs) == []
    assert unresolved("the writer `end_session` was removed", defs) == []
