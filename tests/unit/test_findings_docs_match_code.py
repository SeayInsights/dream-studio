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
"""

from __future__ import annotations

import ast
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


def test_the_documents_name_only_functions_and_code_paths_that_exist():
    defs = _definitions()
    assert len(defs) > 300, "the walk reached a stub, not the repository"
    problems = {}
    for doc in DOCS:
        found = unresolved((REPO / doc).read_text(encoding="utf-8"), defs)
        if found:
            problems[doc] = found
    assert not problems, f"documents name code that does not exist: {problems}"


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
