"""Test-first filing: scaffold the failing test a task names, then file the task against it.

THE GAP (work order c6386a61). Admission refuses a TEST-CHECK that names a file which does
not exist, because a criterion nothing can run cannot fail for the right reason. That is
right, and it leaves an author of NEW code two doors: write the test file by hand before the
task can be filed, or file the task on a declared reason (``--why``), which is an
admission that nothing checks it. The second is the easy one and it weakens the gate.

This is the third door, and it is the one test-first work wants. ``scaffold_failing_test``
writes a stub test that FAILS until its author replaces the body, and ``add_task_test_first``
files the task against it in one step -- so the task carries an executable criterion from
birth, and a close that turns on it cannot pass until the real assertions exist.

Nothing here weakens admission: the filed task goes through the same ``add_task`` door as any
other, and if admission refuses it the scaffold is removed again rather than left behind.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Stamped into every stub so a half-finished scaffold is findable by a plain grep.
SCAFFOLD_MARKER = "SCAFFOLDED-STUB"

_NAME = re.compile(r"^test_[a-z0-9_]+$")


@dataclass
class Scaffold:
    """What was written, and how to take it back."""

    path: Path
    node_id: str
    created_file: bool
    _original: str | None = field(default=None, repr=False)

    def undo(self) -> None:
        """Restore the file to the state it was in before the scaffold touched it."""
        if self.created_file:
            self.path.unlink(missing_ok=True)
        elif self._original is not None:
            self.path.write_text(self._original, encoding="utf-8", newline="")


def _slug(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")
    return ("test_" + slug)[:80].rstrip("_") if slug else "test_scaffolded_task"


def _stub(name: str, title: str) -> str:
    one_line = " ".join(title.split()).replace('"', "'")
    return (
        f"def {name}():\n"
        f'    """{SCAFFOLD_MARKER}: {one_line}"""\n'
        f"    raise AssertionError(\n"
        f'        "{SCAFFOLD_MARKER}: replace this body with the real assertions for: {one_line}"\n'
        f"    )\n"
    )


def scaffold_failing_test(target: str, *, title: str, root: Path) -> Scaffold:
    """Write a failing test stub for ``title`` and return what was written.

    ``target`` is ``<path>.py`` (the test name is derived from the title) or
    ``<path>.py::<test_name>``. The path is relative to ``root`` and must stay inside it.
    An existing file gains the new test; an existing test of that name is never replaced.

    Raises ``ValueError`` with the reason on anything it will not write.
    """
    path_part, _, name = target.partition("::")
    path_part = path_part.strip().replace("\\", "/")
    name = name.strip() or _slug(title)
    candidate = Path(path_part)
    if not path_part.endswith(".py") or candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(
            f"scaffold target {target!r} must be a relative .py path inside the repository"
        )
    base = candidate.name
    if not (base.startswith("test_") or base.endswith("_test.py")):
        raise ValueError(f"scaffold target {path_part!r} is not a test file (test_*.py)")
    if not _NAME.match(name):
        raise ValueError(f"test name {name!r} must match test_[a-z0-9_]+")
    resolved_root = root.resolve()
    full = (resolved_root / candidate).resolve()
    if resolved_root not in full.parents:
        raise ValueError(f"scaffold target {target!r} resolves outside {resolved_root}")

    node_id = f"{path_part}::{name}"
    if full.is_file():
        original = full.read_text(encoding="utf-8")
        if re.search(rf"^\s*(?:async\s+)?def {re.escape(name)}\(", original, re.MULTILINE):
            raise ValueError(
                f"{path_part} already defines {name}; a scaffold never replaces a real test"
            )
        separator = (
            "" if original.endswith("\n\n") else ("\n" if original.endswith("\n") else "\n\n")
        )
        full.write_text(
            original + separator + "\n" + _stub(name, title), encoding="utf-8", newline=""
        )
        return Scaffold(full, node_id, created_file=False, _original=original)

    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(_stub(name, title), encoding="utf-8", newline="")
    return Scaffold(full, node_id, created_file=True)


def add_task_test_first(
    *,
    scaffold_test: str,
    root: Path,
    acceptance_criteria: str | None = None,
    title: str,
    **add_task_kwargs: Any,
) -> dict[str, Any]:
    """Scaffold the failing test, then file the task against it through ``add_task``.

    Refuses when an acceptance criterion is also given (the scaffold IS the criterion), and
    undoes the scaffold when admission refuses the task or the write fails, so a refused
    filing leaves no stub behind.
    """
    from core.work_orders.mutations import add_task

    if acceptance_criteria:
        return {
            "ok": False,
            "error": "pass either an acceptance criterion or a scaffold target, not both:"
            " the scaffolded test is the criterion",
        }
    try:
        scaffold = scaffold_failing_test(scaffold_test, title=title, root=root)
    except ValueError as exc:
        return {"ok": False, "error": f"scaffold refused: {exc}"}

    try:
        result = add_task(
            title=title,
            acceptance_criteria=f"TEST-CHECK: {scaffold.node_id}",
            **add_task_kwargs,
        )
    except BaseException:
        scaffold.undo()
        raise
    if not result.get("ok"):
        scaffold.undo()
        return {**result, "scaffold_undone": True}
    return {
        **result,
        "scaffold": {
            "node_id": scaffold.node_id,
            "path": str(scaffold.path),
            "created_file": scaffold.created_file,
            "note": "the stub fails until its body is replaced with real assertions, and"
            " the task cannot close while it does",
        },
    }
