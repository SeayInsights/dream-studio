"""Test-first filing: `add-task --scaffold-test` and `declared-reasons` (work order c6386a61).

Admission refuses a TEST-CHECK that names a file which does not exist, so a task for code
not written yet could only be filed on a declared reason -- which weakens the gate -- or
after the test file was hand-written. The sanctioned third door scaffolds a FAILING stub and
files the task against it in one step.

What these hold, in the direction that matters: the stub FAILS (a scaffold that passed would
be a free criterion), a refused filing leaves no stub behind, a scaffold never replaces a
real test or escapes the repository, and the report names tasks still on declared reasons.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from core.work_orders import task_scaffold
from core.work_orders.task_scaffold import SCAFFOLD_MARKER, scaffold_failing_test

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-01-01T00:00:00+00:00"


def _run_pytest(root: Path, node_id: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pytest", node_id, "-q", "-p", "no:cacheprovider"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


# -- the scaffold ------------------------------------------------------------------------


def test_the_stub_fails_until_its_body_is_replaced(tmp_path):
    scaffold = scaffold_failing_test(
        "tests/unit/test_new_thing.py", title="Parse the widget header", root=tmp_path
    )
    assert scaffold.node_id == "tests/unit/test_new_thing.py::test_parse_the_widget_header"
    proc = _run_pytest(tmp_path, scaffold.node_id)
    assert proc.returncode != 0, "a scaffold that passes is a free criterion"
    assert SCAFFOLD_MARKER in proc.stdout


def test_an_existing_file_gains_the_test_and_keeps_its_content(tmp_path):
    target = tmp_path / "tests" / "test_a.py"
    target.parent.mkdir(parents=True)
    target.write_text("def test_real():\n    assert True\n", encoding="utf-8")

    scaffold = scaffold_failing_test(
        "tests/test_a.py::test_new_behaviour", title="New behaviour", root=tmp_path
    )

    text = target.read_text(encoding="utf-8")
    assert "def test_real():" in text and "def test_new_behaviour():" in text
    assert _run_pytest(tmp_path, "tests/test_a.py::test_real").returncode == 0
    assert _run_pytest(tmp_path, scaffold.node_id).returncode != 0
    scaffold.undo()
    assert target.read_text(encoding="utf-8") == "def test_real():\n    assert True\n"


def test_undo_removes_a_file_it_created(tmp_path):
    scaffold = scaffold_failing_test("tests/test_b.py", title="Thing", root=tmp_path)
    assert scaffold.path.is_file()
    scaffold.undo()
    assert not scaffold.path.exists()


@pytest.mark.parametrize(
    "target",
    [
        "../outside/test_x.py",
        "tests/../../test_x.py",
        "/etc/test_x.py",
        "C:/temp/test_x.py",
        "tests/helper.py",
        "tests/test_x.txt",
        "tests/test_x.py::NotATest",
        "tests/test_x.py::test_UPPER",
    ],
)
def test_a_scaffold_refuses_what_it_should_not_write(tmp_path, target):
    with pytest.raises(ValueError):
        scaffold_failing_test(target, title="Thing", root=tmp_path)
    assert not any(tmp_path.rglob("*.py")), "a refused scaffold wrote something"


def test_a_scaffold_never_replaces_a_real_test(tmp_path):
    target = tmp_path / "tests" / "test_c.py"
    target.parent.mkdir(parents=True)
    original = "def test_taken():\n    assert 1 == 1\n"
    target.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match="already defines"):
        scaffold_failing_test("tests/test_c.py::test_taken", title="x", root=tmp_path)
    assert target.read_text(encoding="utf-8") == original


# -- filing through add_task -------------------------------------------------------------


def test_a_refused_filing_leaves_no_stub_behind(tmp_path, monkeypatch):
    import core.work_orders.mutations as mutations

    monkeypatch.setattr(
        mutations, "add_task", lambda **_kw: {"ok": False, "error": "admission refused"}
    )
    result = task_scaffold.add_task_test_first(
        scaffold_test="tests/test_d.py", root=tmp_path, title="Thing", work_order_id="w"
    )
    assert result["ok"] is False and result["scaffold_undone"] is True
    assert not (tmp_path / "tests" / "test_d.py").exists()


def test_an_exception_while_filing_also_removes_the_stub(tmp_path, monkeypatch):
    import core.work_orders.mutations as mutations

    def boom(**_kw):
        raise RuntimeError("authority down")

    monkeypatch.setattr(mutations, "add_task", boom)
    with pytest.raises(RuntimeError):
        task_scaffold.add_task_test_first(
            scaffold_test="tests/test_e.py", root=tmp_path, title="Thing", work_order_id="w"
        )
    assert not (tmp_path / "tests" / "test_e.py").exists()


def test_a_scaffold_and_an_acceptance_criterion_are_exclusive(tmp_path):
    result = task_scaffold.add_task_test_first(
        scaffold_test="tests/test_f.py",
        root=tmp_path,
        acceptance_criteria="TEST-CHECK: tests/x.py::y",
        title="Thing",
        work_order_id="w",
    )
    assert result["ok"] is False and "not both" in result["error"]
    assert not (tmp_path / "tests").exists()


# -- through the real CLI, against a throwaway home --------------------------------------


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"
    db = home / "state" / "studio.db"
    db.parent.mkdir(parents=True)
    bootstrap_database(db)
    repo = tmp_path / "repo"
    repo.mkdir()
    pid, mid, wid = (str(uuid.uuid4()) for _ in range(3))
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, created_at,"
        " updated_at) VALUES (?,?,?,?,?,?)",
        (pid, "P", "", "active", NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones (milestone_id, project_id, title, description, status,"
        " order_index, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (mid, pid, "M", "", "active", 1, NOW, NOW),
    )
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
        " description, work_order_type, status, sequence_order, created_at, updated_at,"
        " last_updated_at) VALUES (?,?,?,?,?,?,'created',1,?,?,?)",
        (wid, pid, mid, "WO", "desc", "cleanup", NOW, NOW, NOW),
    )
    conn.commit()
    conn.close()
    return {"home": home, "db": db, "repo": repo, "pid": pid, "wid": wid}


def _cli(world, *args):
    proc = subprocess.run(
        [sys.executable, "-m", "interfaces.cli.ds", "work-order", *args],
        cwd=world["repo"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        env={
            **os.environ,
            "PYTHONPATH": str(REPO_ROOT),
            "DREAM_STUDIO_HOME": str(world["home"]),
            "DREAM_STUDIO_DB_PATH": str(world["db"]),
        },
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _tasks(world):
    conn = sqlite3.connect(str(world["db"]))
    try:
        return conn.execute(
            "SELECT title, acceptance_criteria FROM business_tasks WHERE work_order_id = ?",
            (world["wid"],),
        ).fetchall()
    finally:
        conn.close()


def test_the_cli_files_a_task_against_a_scaffolded_failing_test(world):
    code, out = _cli(
        world,
        "add-task",
        world["wid"],
        "--title",
        "Parse the widget header",
        "--scaffold-test",
        "tests/test_widget.py",
        "--project",
        world["pid"],
    )
    assert code == 0, out
    node_id = "tests/test_widget.py::test_parse_the_widget_header"
    assert _tasks(world) == [("Parse the widget header", f"TEST-CHECK: {node_id}")]
    assert (world["repo"] / "tests" / "test_widget.py").is_file()
    assert _run_pytest(world["repo"], node_id).returncode != 0


def test_without_the_flag_the_same_unwritten_test_is_still_refused(world):
    """Admission is not weakened: naming a file that does not exist is still refused."""
    code, out = _cli(
        world,
        "add-task",
        world["wid"],
        "--title",
        "Parse the widget header",
        "--acceptance",
        "TEST-CHECK: tests/test_widget.py::test_parse_the_widget_header",
        "--project",
        world["pid"],
    )
    assert code == 1 and "refused to file this task" in out, out
    assert "--scaffold-test" in out, "the refusal must name the sanctioned way out"
    assert _tasks(world) == []


def test_a_refused_scaffold_filing_leaves_nothing_behind(world):
    """A second task with the same title is a duplicate: refused, and its stub removed."""
    args = (
        "add-task",
        world["wid"],
        "--title",
        "Parse the widget header",
        "--project",
        world["pid"],
    )
    assert _cli(world, *args, "--scaffold-test", "tests/test_one.py")[0] == 0
    code, out = _cli(world, *args, "--scaffold-test", "tests/test_two.py")
    assert code == 1, out
    assert not (world["repo"] / "tests" / "test_two.py").exists()
    assert len(_tasks(world)) == 1


def test_declared_reasons_lists_the_tasks_still_on_one(world):
    _cli(
        world,
        "add-task",
        world["wid"],
        "--title",
        "A design judgement",
        "--why",
        "this claim is a judgement call that no test can compute",
        "--project",
        world["pid"],
    )
    _cli(
        world,
        "add-task",
        world["wid"],
        "--title",
        "Real work",
        "--scaffold-test",
        "tests/test_real.py",
        "--project",
        world["pid"],
    )
    code, out = _cli(world, "declared-reasons")
    assert code == 0, out
    report = json.loads(out)
    assert report["status"] == "computed" and report["count"] == 1
    assert report["tasks"][0]["title"] == "A design judgement"
    assert "judgement call" in report["tasks"][0]["reason"]


def test_declared_reasons_is_unknown_not_empty_when_the_authority_is_unreadable(tmp_path):
    from core.work_orders.task_criteria_measure import declared_reason_tasks

    report = declared_reason_tasks(tmp_path / "missing.db")
    assert report["status"] == "unknown" and "tasks" not in report
