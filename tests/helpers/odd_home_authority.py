"""A real authority database in a home directory whose name is not URL-safe.

A read-only reader opens the authority through a ``file:`` URI. Built by hand from the
path, the URI treats a ``#`` as the start of a fragment and a ``%41`` as the letter
``A``: in a home named ``h#sh`` the reader opens ``.../h`` -- an empty database SQLite
creates for the purpose, so every table is missing and every query answers "nothing" --
and in a home named ``p%41`` it opens a path that does not exist. A close gate that reads
the authority that way judges an empty one, and says so as if it had looked.

``ODD_HOME_NAMES`` are the directory names the readers are run from. ``seed_authority``
builds the full migrated schema once per session and puts the same small, known data in
every copy, so a reader's answer from an odd home can be compared with its answer from a
plain one: the data is the only thing that differs from "could not look".
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

#: A hash (fragment), a percent escape (``%41`` is ``A``), and a percent-encoded hash.
ODD_HOME_NAMES = ("h#sh", "p%41", "a%23b")

PROJECT_ID = "proj-odd"
MILESTONE_ID = "ms-odd"
WORK_ORDER_ID = "aaaa1111-0000-4000-8000-000000000001"
PUSHED_WORK_ORDER_ID = "bbbb2222-0000-4000-8000-000000000002"
SHA = "c0ffee" * 6 + "c0ff"
NODE_ID = "tests/unit/test_odd_home.py::test_it"
MARKER_CRITERION = "SQL-CHECK: SELECT COUNT(*) FROM business_work_orders"


@dataclass(frozen=True)
class OddHome:
    home: Path
    db: Path
    repo: Path


def _template(tmp_path_factory) -> Path:
    from core.config.sqlite_bootstrap import run_migrations

    path = tmp_path_factory.mktemp("odd-home-template") / "studio.db"
    conn = sqlite3.connect(path)
    try:
        run_migrations(conn, apply_unreleased=True)
        conn.commit()
    finally:
        conn.close()
    return path


def seed_authority(db: Path, repo: Path) -> None:
    """The known data every reader's answer is checked against."""
    from core.work_orders.admission import DECLARED_PREFIX
    from core.work_orders.range_attribution import OWNERSHIP_KEY, OWNERSHIP_KIND

    now = "2026-01-01T00:00:00+00:00"
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO business_projects (project_id, name, status, created_at, updated_at,"
            " project_path) VALUES (?, 'Odd', 'active', ?, ?, ?)",
            (PROJECT_ID, now, now, str(repo)),
        )
        conn.execute(
            "INSERT INTO business_milestones (milestone_id, project_id, title, status,"
            " created_at, updated_at) VALUES (?, ?, 'Odd milestone', 'pending', ?, ?)",
            (MILESTONE_ID, PROJECT_ID, now, now),
        )
        for wo_id, status in ((WORK_ORDER_ID, "in_progress"), (PUSHED_WORK_ORDER_ID, "pushed")):
            conn.execute(
                "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id,"
                " title, status, description, work_order_type, created_at, updated_at,"
                " originating_symptom) VALUES (?, ?, ?, ?, ?, 'no boundary', 'infrastructure',"
                " ?, ?, ?)",
                (wo_id, PROJECT_ID, MILESTONE_ID, f"title {wo_id[:4]}", status, now, now, "x"),
            )
        tasks = (
            ("t-checked", WORK_ORDER_ID, "pending", MARKER_CRITERION + f"\n{NODE_ID}", "has one"),
            ("t-declared", WORK_ORDER_ID, "pending", None, f"{DECLARED_PREFIX} cannot compute"),
            ("t-bare", WORK_ORDER_ID, "pending", None, "nothing"),
        )
        for task_id, wo_id, status, criterion, description in tasks:
            conn.execute(
                "INSERT INTO business_tasks (task_id, work_order_id, project_id, title,"
                " description, status, created_at, updated_at, acceptance_criteria)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (task_id, wo_id, PROJECT_ID, task_id, description, status, now, now, criterion),
            )
        conn.execute(
            "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key,"
            " content, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                PUSHED_WORK_ORDER_ID,
                OWNERSHIP_KIND,
                OWNERSHIP_KEY,
                json.dumps({"commits": [SHA]}),
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO security_events (event_id, event_kind, project_id, severity, title,"
            " created_at) VALUES ('e1', 'finding.recorded', ?, 'high', 'a finding', ?)",
            (PROJECT_ID, now),
        )
        conn.execute(
            "INSERT INTO business_clients (client_id, name, status, created_at, updated_at)"
            " VALUES ('c1', 'Acme', 'active', ?, ?)",
            (now, now),
        )
        conn.execute(
            "UPDATE business_projects SET client_id = 'c1' WHERE project_id = ?", (PROJECT_ID,)
        )
        conn.execute(
            "INSERT INTO ai_canonical_events (event_id, received_at, event_type, event_timestamp,"
            " schema_version, trace, payload, severity, source, project_id, model_id)"
            " VALUES ('ev1', ?, 'token.consumed', ?, 1, '{}', ?, 'info', 'test', ?, 'claude-sonnet-4')",
            (now, now, json.dumps({"input_tokens": 10, "output_tokens": 5}), PROJECT_ID),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(params=ODD_HOME_NAMES)
def odd_home(request, tmp_path, tmp_path_factory) -> OddHome:
    """The seeded authority inside a home named for each of ``ODD_HOME_NAMES``.

    The migrated schema is built once per pytest session (about three seconds) and copied.
    """
    template = getattr(request.config, "_odd_home_template", None)
    if template is None:
        template = request.config._odd_home_template = _template(tmp_path_factory)
    home = tmp_path / request.param
    home.mkdir()
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    db = home / "studio.db"
    shutil.copyfile(template, db)
    seed_authority(db, repo)
    return OddHome(home=home, db=db, repo=repo)
