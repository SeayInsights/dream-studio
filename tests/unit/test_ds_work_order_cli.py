from __future__ import annotations

import os
from pathlib import Path

import pytest

# -- ds work-order show: the whole of one work order, in any status -----------------------
#
# What was authored could not be read back without SQL: `list` returns six columns, `tasks`
# omits a task's purpose unless asked,
# and `project state` shows a description only for the ready set. These drive the real
# parser and dispatcher against a temporary authority.

_SHOW_NOW = "2026-12-18T00:00:00+00:00"


@pytest.fixture
def authority(tmp_path):
    import sqlite3

    from core.config.sqlite_bootstrap import bootstrap_database

    db = tmp_path / "state" / "studio.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_database(db)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, created_at,"
        " updated_at) VALUES ('p1', 'P', '', 'active', ?, ?)",
        (_SHOW_NOW, _SHOW_NOW),
    )
    conn.execute(
        "INSERT INTO business_milestones (milestone_id, project_id, title, description,"
        " status, order_index, created_at, updated_at)"
        " VALUES ('m1', 'p1', 'The milestone', '', 'active', 1, ?, ?)",
        (_SHOW_NOW, _SHOW_NOW),
    )
    conn.commit()
    conn.close()
    return db


def _insert_wo(db: Path, wid: str, title: str, *, status="created", description="", prio="normal"):
    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
        " description, work_order_type, status, priority, created_at, updated_at)"
        " VALUES (?, 'p1', 'm1', ?, ?, 'infrastructure', ?, ?, ?, ?)",
        (wid, title, description, status, prio, _SHOW_NOW, _SHOW_NOW),
    )
    conn.commit()
    conn.close()


def _insert_task(db: Path, tid: str, wid: str, title: str, description: str, criterion):
    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description,"
        " status, created_at, updated_at, acceptance_criteria)"
        " VALUES (?, ?, 'p1', ?, ?, 'pending', ?, ?, ?)",
        (tid, wid, title, description, _SHOW_NOW, _SHOW_NOW, criterion),
    )
    conn.commit()
    conn.close()


def _insert_dep(db: Path, waiting: str, needed: str):
    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO work_order_dependencies (work_order_id, depends_on_id, created_at)"
        " VALUES (?, ?, ?)",
        (waiting, needed, _SHOW_NOW),
    )
    conn.commit()
    conn.close()


def _drive(argv: list[str], db: Path) -> tuple[int, str, str]:
    """Run `ds work-order <argv>` through the real parser and dispatcher."""
    import argparse
    import contextlib
    import io

    from interfaces.cli.commands import work_order_dispatch as wo_cmd

    home = db.parent.parent
    parser = argparse.ArgumentParser(prog="ds")
    sub = parser.add_subparsers(dest="command", required=True)
    wo_cmd.register(sub)
    args = parser.parse_args(["work-order", *argv])
    prior = {k: os.environ.get(k) for k in ("DREAM_STUDIO_HOME", "DREAM_STUDIO_DB_PATH")}
    os.environ["DREAM_STUDIO_HOME"] = str(home)
    os.environ["DREAM_STUDIO_DB_PATH"] = str(db)
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wo_cmd.dispatch(args, source_root=home, dream_studio_home=home)
    finally:
        for key, value in prior.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return code, out.getvalue(), err.getvalue()


def _show(authority, wid: str) -> dict:
    from core.work_orders.queries import get_work_order

    return get_work_order(
        work_order_id=wid,
        source_root=authority.parent.parent,
        dream_studio_home=authority.parent.parent,
    )


def test_show_work_order_returns_a_never_started_work_order_whole(authority):
    from core.work_orders.admission import DECLARED_PREFIX

    description = "Why this exists. Module boundary: core/a.py, docs."
    _insert_wo(authority, "wo-created", "Never started", description=description, prio="defect")
    _insert_task(authority, "t1", "wo-created", "Has a check", "does a thing", "TEST-CHECK: x")
    _insert_task(
        authority,
        "t2",
        "wo-created",
        "Declared",
        f"body\n\n{DECLARED_PREFIX} a person decides",
        None,
    )

    result = _show(authority, "wo-created")

    assert result["ok"] is True
    assert result["status"] == "created"
    assert result["description"] == description
    assert result["description_length"] == len(description)
    assert result["priority"] == "defect"
    assert result["type"] == "infrastructure"
    assert result["milestone"] == {"id": "m1", "title": "The milestone"}
    assert result["module_boundary"] == ["core/a.py", "docs"]
    by_id = {t["task_id"]: t for t in result["tasks"]}
    assert by_id["t1"]["acceptance_criteria"] == "TEST-CHECK: x"
    assert "why" not in by_id["t1"]
    assert by_id["t2"]["acceptance_criteria"] is None
    assert by_id["t2"]["why"] == "a person decides"


def test_show_work_order_shows_a_dependency_from_both_ends(authority):
    _insert_wo(authority, "wo-first", "First", status="closed")
    _insert_wo(authority, "wo-second", "Second")
    _insert_dep(authority, "wo-second", "wo-first")

    waiting = _show(authority, "wo-second")
    needed = _show(authority, "wo-first")

    assert waiting["depends_on"] == [
        {"work_order_id": "wo-first", "title": "First", "status": "closed"}
    ]
    assert waiting["blocks"] == []
    assert needed["blocks"] == [
        {"work_order_id": "wo-second", "title": "Second", "status": "created"}
    ]
    assert needed["depends_on"] == []


def test_show_work_order_reads_back_what_amend_boundary_wrote(authority, tmp_path, monkeypatch):
    """The reader is bound to the writer: the event amend-boundary emits is captured and
    stored, then read back, so a change to the payload keys fails here."""
    import json
    import sqlite3

    import spool.writer as spool_writer

    from core.work_orders.amend_boundary import amend_module_boundary

    home = authority.parent.parent
    (home / "core").mkdir()
    (home / "docs").mkdir()
    _insert_wo(authority, "wo-amended", "Amended", description="Intent. Module boundary: core.")
    captured: list[dict] = []
    monkeypatch.setattr(spool_writer, "write_event", captured.append)
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(authority))

    result = amend_module_boundary(
        work_order_id="wo-amended",
        module_boundary="core, docs",
        reason="The work also edits the docs, which the first boundary did not name.",
        source_root=home,
        dream_studio_home=home,
    )
    assert result["ok"], result
    event = captured[0]
    conn = sqlite3.connect(str(authority))
    conn.execute(
        "INSERT INTO business_canonical_events (event_id, event_type, event_timestamp,"
        " payload, work_order_id) VALUES (?, ?, ?, ?, ?)",
        (
            event["event_id"],
            event["event_type"],
            event["timestamp"],
            json.dumps(event["payload"]),
            "wo-amended",
        ),
    )
    conn.commit()
    conn.close()

    shown = _show(authority, "wo-amended")

    assert shown["module_boundary"] == ["core", "docs"]
    assert len(shown["boundary_amendments"]) == 1
    amendment = shown["boundary_amendments"][0]
    assert amendment["previous"] == ["core"]
    assert amendment["module_boundary"] == ["core", "docs"]
    assert "docs" in amendment["reason"]


def test_show_work_order_unknown_id_names_the_id(authority):
    result = _show(authority, "wo-nope")

    assert result["ok"] is False
    assert "wo-nope" in result["error"]


@pytest.mark.parametrize("status", ["created", "in_progress", "closed"])
def test_show_cli_prints_a_work_order_in_any_status(authority, status):
    import json

    _insert_wo(authority, "wo-any", "Any status", status=status, description="Body.")

    code, out, _err = _drive(["show", "wo-any"], authority)

    assert code == 0
    printed = json.loads(out)
    assert printed["work_order_id"] == "wo-any"
    assert printed["status"] == status


def test_show_cli_unknown_id_exits_nonzero_with_the_id(authority):
    code, out, _err = _drive(["show", "wo-nope"], authority)

    assert code == 1
    assert "wo-nope" in out


def test_show_cli_help_says_what_it_shows_and_where_a_tasks_full_text_is(authority, capsys):
    import argparse

    from interfaces.cli.commands import work_order_dispatch as wo_cmd

    parser = argparse.ArgumentParser(prog="ds")
    wo_cmd.register(parser.add_subparsers(dest="command"))
    with pytest.raises(SystemExit):
        parser.parse_args(["work-order", "--help"])
    text = " ".join(capsys.readouterr().out.split())

    assert "tasks --verbose" in text


# -- ds work-order show --graph: which work orders wait on which -----------------------


def _graph(authority, **kwargs) -> dict:
    from core.work_orders.queries import dependency_graph

    home = authority.parent.parent
    return dependency_graph(source_root=home, dream_studio_home=home, **kwargs)


def _by_id(graph: dict) -> dict:
    return {w["work_order_id"]: w for w in graph["work_orders"]}


def test_dependency_graph_lists_blockers_unblocks_and_the_ready_set(authority):
    _insert_wo(authority, "wo-done", "Done", status="closed")
    _insert_wo(authority, "wo-open", "Still open")
    _insert_wo(authority, "wo-waits-open", "Waits on the open one")
    _insert_wo(authority, "wo-waits-done", "Waits on the closed one")
    _insert_dep(authority, "wo-waits-open", "wo-open")
    _insert_dep(authority, "wo-waits-done", "wo-done")

    graph = _graph(authority)
    nodes = _by_id(graph)

    assert "wo-done" not in nodes  # closed work orders are left out by default
    assert nodes["wo-open"]["ready"] is True
    assert nodes["wo-open"]["blocked"] is False
    assert [e["work_order_id"] for e in nodes["wo-open"]["blocks"]] == ["wo-waits-open"]
    assert nodes["wo-waits-open"]["ready"] is False
    assert nodes["wo-waits-open"]["blocked"] is True
    assert nodes["wo-waits-open"]["depends_on"] == [
        {"work_order_id": "wo-open", "title": "Still open", "status": "created"}
    ]
    # An edge to a closed work order is shown, with its status, and does not block.
    assert nodes["wo-waits-done"]["depends_on"][0]["status"] == "closed"
    assert nodes["wo-waits-done"]["blocked"] is False
    assert nodes["wo-waits-done"]["ready"] is True
    assert graph["edge_count"] == 2
    assert graph["ready_count"] == 2


def test_dependency_graph_agrees_with_show_about_every_edge(authority):
    _insert_wo(authority, "wo-a", "A")
    _insert_wo(authority, "wo-b", "B")
    _insert_dep(authority, "wo-b", "wo-a")

    nodes = _by_id(_graph(authority))

    for wid in ("wo-a", "wo-b"):
        shown = _show(authority, wid)
        assert nodes[wid]["depends_on"] == shown["depends_on"]
        assert nodes[wid]["blocks"] == shown["blocks"]


def test_dependency_graph_include_closed_and_project_filter(authority):
    _insert_wo(authority, "wo-done", "Done", status="closed")
    _insert_wo(authority, "wo-open", "Open")
    assert "wo-done" in _by_id(_graph(authority, include_closed=True))
    assert _graph(authority, project_id="no-such-project")["work_orders"] == []
    assert "wo-open" in _by_id(_graph(authority, project_id="p1"))


def test_graph_cli_prints_the_graph_and_refuses_misuse(authority):
    import json

    _insert_wo(authority, "wo-a", "A")
    _insert_wo(authority, "wo-b", "B")
    _insert_dep(authority, "wo-b", "wo-a")

    code, out, _err = _drive(["show", "--graph"], authority)
    assert code == 0
    printed = json.loads(out)
    assert {w["work_order_id"] for w in printed["work_orders"]} == {"wo-a", "wo-b"}

    for argv in (["show"], ["show", "wo-a", "--graph"], ["show", "wo-a", "--include-closed"]):
        code, out, err = _drive(argv, authority)
        assert code == 1, argv
        assert out == ""
        assert err
