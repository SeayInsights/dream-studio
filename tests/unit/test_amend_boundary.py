"""amend-boundary judges a boundary's paths against the work order's own project.

It judged `Path(source_root)`, which is neither the project the work order belongs to nor
the current directory, so amending another project's work order from inside that project's
repository refused paths that exist there -- "these paths do not exist" -- and passed only
once --source-root was pointed at the repository. The error named the paths but not the
root it searched, so the operator was told something false.
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import pytest

from core.work_orders.amend_boundary import amend_module_boundary

_NOW = "2026-12-18T00:00:00+00:00"
_REASON = "The work also edits these paths, which the first boundary did not name."


@pytest.fixture
def authority(tmp_path, monkeypatch):
    import spool.writer as spool_writer

    from core.config.sqlite_bootstrap import bootstrap_database

    home = tmp_path / "home"
    db = home / "state" / "studio.db"
    db.parent.mkdir(parents=True)
    bootstrap_database(db)
    monkeypatch.setenv("DREAM_STUDIO_DB_PATH", str(db))
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(home))
    monkeypatch.setattr(spool_writer, "write_event", lambda event: None)
    return home


def _work_order(home: Path, *, project_path: Path | None, wid: str = "wo-1") -> str:
    conn = sqlite3.connect(str(home / "state" / "studio.db"))
    conn.execute(
        "INSERT INTO business_projects (project_id, name, description, status, created_at,"
        " updated_at, project_path) VALUES ('p1', 'P', '', 'active', ?, ?, ?)",
        (_NOW, _NOW, str(project_path) if project_path else None),
    )
    conn.execute(
        "INSERT INTO business_work_orders (work_order_id, project_id, title, description,"
        " work_order_type, status, created_at, updated_at)"
        " VALUES (?, 'p1', 'T', 'Intent. Module boundary: old.', 'infrastructure', 'created', ?, ?)",
        (wid, _NOW, _NOW),
    )
    conn.commit()
    conn.close()
    return wid


def _amend(home: Path, wid: str, boundary: str, *, source_root: Path | None = None) -> dict:
    return amend_module_boundary(
        work_order_id=wid,
        module_boundary=boundary,
        reason=_REASON,
        source_root=source_root or home,
        dream_studio_home=home,
    )


def test_a_path_in_the_project_passes_when_source_root_does_not_hold_it(authority, tmp_path):
    project = tmp_path / "other-project"
    (project / "src" / "api").mkdir(parents=True)
    (project / "scripts").mkdir()
    wid = _work_order(authority, project_path=project)

    result = _amend(authority, wid, "src/api, scripts", source_root=authority)

    assert result["ok"], result
    assert result["searched_roots"] == [{"path": str(project), "source": "project_path"}]


def test_a_missing_path_is_refused_and_the_error_names_the_root(authority, tmp_path):
    project = tmp_path / "other-project"
    project.mkdir()
    wid = _work_order(authority, project_path=project)

    result = _amend(authority, wid, "src/nowhere")

    assert result["ok"] is False
    assert str(project) in result["error"]
    assert "project_path" in result["error"]
    assert "src/nowhere" in result["error"]
    assert result["searched_roots"] == [{"path": str(project), "source": "project_path"}]
    assert "directory" in result["error"]  # a not-yet-existing file is named by its directory


def test_a_project_with_no_registered_path_is_judged_against_source_root(authority, tmp_path):
    held = tmp_path / "caller-root"
    (held / "tools").mkdir(parents=True)
    wid = _work_order(authority, project_path=None)

    ok = _amend(authority, wid, "tools", source_root=held)
    refused = _amend(authority, wid, "missing", source_root=held)

    assert ok["searched_roots"] == [{"path": str(held), "source": "source_root fallback"}]
    assert refused["ok"] is False
    assert "source_root fallback" in refused["error"]
    assert str(held) in refused["error"]


def test_a_container_accepts_a_path_that_exists_under_any_repository(authority, tmp_path):
    container = tmp_path / "workspace"
    for name in ("alpha", "beta"):
        (container / name / ".git").mkdir(parents=True)
    (container / "alpha" / "api").mkdir()
    (container / "beta" / "web").mkdir()
    wid = _work_order(authority, project_path=container)

    result = _amend(authority, wid, "api, web")

    assert result["ok"], result
    assert {r["path"] for r in result["searched_roots"]} >= {
        str(container / "alpha"),
        str(container / "beta"),
    }


def test_a_registered_path_that_cannot_be_resolved_is_not_judged_against_source_root(
    authority, tmp_path
):
    gone = tmp_path / "moved-away"
    wid = _work_order(authority, project_path=gone)
    (authority / "docs").mkdir()  # exists under source_root, which must not rescue it

    result = _amend(authority, wid, "docs")

    assert result["ok"] is False
    assert str(gone) in result["error"]


def test_an_unknown_work_order_id_still_fails_with_the_id(authority):
    result = _amend(authority, "wo-nope", "docs")

    assert result["ok"] is False
    assert "wo-nope" in result["error"]


def test_a_bare_directory_is_kept_as_declared(authority, tmp_path):
    project = tmp_path / "proj"
    (project / "docs").mkdir(parents=True)
    wid = _work_order(authority, project_path=project)

    result = _amend(authority, wid, "docs")

    assert result["ok"], result
    assert result["module_boundary"] == ["docs"]


def _subparser_help(name: str) -> str:
    from interfaces.cli.commands import work_order_dispatch as wo_cmd

    parser = argparse.ArgumentParser(prog="ds")
    wo_cmd.register(parser.add_subparsers(dest="command"))
    sub = next(
        a
        for a in parser._subparsers._group_actions[0].choices["work-order"]._actions
        if isinstance(a, argparse._SubParsersAction)
    )
    return " ".join(sub.choices[name].format_help().split())


def test_help_says_which_root_paths_are_judged_against_and_that_create_does_not_judge():
    amend = _subparser_help("amend-boundary")
    create = _subparser_help("create")

    assert "project" in amend and "--source-root" in amend
    assert "does not exist yet" in amend or "not exist yet" in amend
    assert "does not check" in create and "amend-boundary" in create
