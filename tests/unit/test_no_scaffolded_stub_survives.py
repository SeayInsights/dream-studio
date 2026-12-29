"""A test scaffolded by `add-task --scaffold-test` cannot reach the repository unreplaced.

`add-task --scaffold-test PATH` writes a test that FAILS until its author replaces the body, so
a task can be filed test-first. That stub exists to be replaced. One that is committed as it
was written is a failing test that CI discovers only after the push, and one left untracked in
a checkout blocks that checkout from updating once the real test lands at the same path
(2026-12-29: fourteen of them sat in the project root until deleted by hand).

This scans every test file for the stub's own body. The marker also appears in
`core/work_orders/task_scaffold.py` and its tests, which write and read stubs in temporary
directories; they name it through the `SCAFFOLD_MARKER` constant, never as a literal string
in a test body, so a literal here is a stub that survived.
"""

from __future__ import annotations

from pathlib import Path

from core.work_orders.task_scaffold import SCAFFOLD_MARKER, scaffold_failing_test

REPO_ROOT = Path(__file__).resolve().parents[2]
_UNREPLACED = f"{SCAFFOLD_MARKER}: replace this body"
_THIS_FILE = Path(__file__).resolve()


def unreplaced_stubs(tests_dir: Path, *, skip: Path | None = None) -> list[str]:
    """Test files under ``tests_dir`` that still hold a scaffold stub's failing body."""
    found = []
    for path in sorted(tests_dir.rglob("*.py")):
        if skip is not None and path.resolve() == skip:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if _UNREPLACED in text:
            found.append(path.relative_to(tests_dir).as_posix())
    return found


def test_no_test_file_in_the_repository_holds_an_unreplaced_scaffold_stub():
    stubs = unreplaced_stubs(REPO_ROOT / "tests", skip=_THIS_FILE)
    assert not stubs, (
        "scaffolded stub(s) still hold the failing body `add-task --scaffold-test` wrote: "
        + ", ".join(stubs)
        + ". Replace the body with the real assertions, or delete the file if the task "
        "was dropped."
    )


def test_the_scan_finds_a_real_scaffolded_stub(tmp_path):
    """The mutation: a stub written by the real scaffolder is found, so the scan cannot
    pass by looking for text the scaffolder no longer writes."""
    tests_dir = tmp_path / "tests"
    scaffold_failing_test("tests/unit/test_new_thing.py", title="Does the new thing", root=tmp_path)
    assert unreplaced_stubs(tests_dir) == ["unit/test_new_thing.py"]


def test_a_stub_whose_body_was_replaced_is_not_flagged(tmp_path):
    tests_dir = tmp_path / "tests"
    scaffold_failing_test("tests/unit/test_new_thing.py", title="Does the new thing", root=tmp_path)
    (tests_dir / "unit" / "test_new_thing.py").write_text(
        "def test_does_the_new_thing():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    assert unreplaced_stubs(tests_dir) == []
