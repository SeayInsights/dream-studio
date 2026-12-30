"""The `ds work-order` status and ordering commands the launcher hands to Rust, run through both
implementations.

Machine-specific, like `test_ds_rust_routing.py` (marked install_check, never collected by
default, FAILS when `DS_RS_BIN` is not set):

    DS_RS_BIN=rust/target/debug/ds-rs py -m pytest -m install_check tests/install_checks/test_ds_rust_wo_routing.py

One authority, migrated by Python and seeded with work orders in every phase, is copied to a
second home. Each command line runs in Python (`DS_FORCE_PYTHON=1`) on one and through `ds-rs
ds` on the other: standard output (byte for byte, line endings included), standard error and the
exit code must be equal, and so must what the command left behind: the work-order rows, the
dependency edges and the events in the spool, with the ids and times a run makes normalised
(they differ between any two runs, Python against Python included). A line Rust declines (exit
78, nothing printed, nothing written) must leave the home exactly as it found it.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from interfaces.cli import ds_route
from tests.install_checks.test_ds_rust_routing import (
    REPO_ROOT,
    _ds,
    _env,
    _real_binary,
    recording_wrapper,
)

pytestmark = pytest.mark.install_check


@pytest.fixture
def real_rs() -> Path:
    return _real_binary()


MIGRATIONS = REPO_ROOT / "core" / "event_store" / "migrations"

P1 = "p1"
#: Work orders by phase; `blocked-pushed` was blocked from `pushed`, `blocked-old` from nothing.
WORK_ORDERS = {
    "w-created": ("created", None),
    "w-progress": ("in_progress", None),
    "w-review": ("in_review", None),
    "w-pushed": ("pushed", None),
    "w-ci": ("ci_issues", None),
    "w-closed": ("closed", None),
    "w-blocked-pushed": ("blocked", "pushed"),
    "w-blocked-old": ("blocked", None),
    "w-spare": ("in_progress", None),
    "w-deleted": ("deleted", None),
}

#: Tasks of the work orders above: (task id, work order, status).
TASKS = [
    ("t-pending", "w-progress", "pending"),
    ("t-doing", "w-progress", "in_progress"),
    ("t-done", "w-progress", "done"),
    ("t-gone", "w-progress", "deleted"),
    ("t-closed", "w-closed", "done"),
]

#: Stored artifacts: (work order, kind, instance, content). The `review_verdict` one is inside a
#: provenance envelope, which `artifact` unwraps; one has Windows line endings, one is empty.
ARTIFACTS = [
    ("w-created", "api_contract", "", "GET /things -> 200\nPOST /things -> 201\n"),
    ("w-created", "eval", "unit", "# eval\n\u00e9 \U0001f600 unicode \u2014 and 'quotes'\n"),
    (
        "w-created",
        "review_verdict",
        "",
        json.dumps(
            {
                "__ds_envelope__": 1,
                "generator": "test",
                "created_at": "2029-12-01T00:00:00+00:00",
                "head_commit_sha": None,
                "content": "verdict: green\n",
            },
            indent=2,
        ),
    ),
    ("w-created", "report", "crlf", "line one\r\nline two\r\n"),
    ("w-created", "report", "empty", ""),
    ("w-created", "context", "", "no trailing newline"),
]

AMEND_WHY = "the scope grew to cover the new module"
CARRY_WHY = "the remaining tasks belong to the reporting rewrite"

#: Command lines (after `--home H`) Rust answers, and that must equal Python's answer. Success
#: AND refusal paths of every command.
ANSWERED = [
    # block / unblock
    ["work-order", "block", "w-created", "--reason", "waiting on the design"],
    ["work-order", "block", "w-created", "--reason=waiting on the design"],
    ["work-order", "block", "--reason", "x", "w-progress"],
    ["work-order", "block", "w-pushed", "--reason", "needs 'quotes', \"double\" and \u00e9\u00e8"],
    ["work-order", "block", "w-ci", "--reason", ""],
    ["work-order", "block", "w-closed", "--reason", "x"],
    ["work-order", "block", "w-blocked-pushed", "--reason", "x"],
    ["work-order", "block", "nope", "--reason", "x"],
    ["work-order", "unblock", "w-blocked-pushed"],
    ["work-order", "unblock", "w-blocked-old"],
    ["work-order", "unblock", "w-created"],
    ["work-order", "unblock", "nope"],
    # review / pushed / ci-failed
    ["work-order", "review", "w-progress"],
    ["work-order", "review", "w-progress", "--note", "handing over"],
    ["work-order", "review", "w-review"],
    ["work-order", "review", "w-created"],
    ["work-order", "review", "w-closed"],
    ["work-order", "review", "w-blocked-pushed"],
    ["work-order", "review", "nope"],
    ["work-order", "pushed", "w-review", "--note", "PR #12 on feat/x"],
    ["work-order", "pushed", "w-review", "--note="],
    ["work-order", "pushed", "w-pushed"],
    ["work-order", "pushed", "w-progress"],
    ["work-order", "pushed", "w-ci"],
    ["work-order", "ci-failed", "w-pushed", "--note", "run 4421: unit shard 3"],
    ["work-order", "ci-failed", "w-pushed"],
    ["work-order", "ci-failed", "w-ci"],
    ["work-order", "ci-failed", "w-review"],
    ["work-order", "ci-failed", "w-closed"],
    # set-order
    ["work-order", "set-order", "w-created", "10"],
    ["work-order", "set-order", "w-created", "0"],
    ["work-order", "set-order", "w-created", "0070"],
    ["work-order", "set-order", "w-closed", "9223372036854775807"],
    ["work-order", "set-order", "nope", "10"],
    # add-dep / remove-dep
    ["work-order", "add-dep", "w-created", "w-progress"],
    ["work-order", "add-dep", "w-progress", "w-closed"],  # already there
    ["work-order", "add-dep", "w-created", "w-created"],
    ["work-order", "add-dep", "nope", "w-created"],
    ["work-order", "add-dep", "w-created", "nope"],
    ["work-order", "remove-dep", "w-progress", "w-closed"],
    ["work-order", "remove-dep", "w-progress", "w-created"],
    ["work-order", "remove-dep", "nope", "w-created"],
    # delete
    ["work-order", "delete", "w-created", "--reason", "wrong repo"],
    ["work-order", "delete", "w-progress", "--reason", "  padded \u00e9  "],
    ["work-order", "delete", "w-closed", "--reason=closed in error"],
    ["work-order", "delete", "w-blocked-old", "--reason", "x"],
    ["work-order", "delete", "w-created", "--reason", ""],
    ["work-order", "delete", "w-created", "--reason", "   "],
    ["work-order", "delete", "w-deleted", "--reason", "x"],
    ["work-order", "delete", "nope", "--reason", "x"],
    # affirm-impact
    ["work-order", "affirm-impact", "w-created"],
    ["work-order", "affirm-impact", "w-created", "--auth", "--note", "touches the token"],
    ["work-order", "affirm-impact", "--changelog", "w-created", "--migration"],
    [
        "work-order",
        "affirm-impact",
        "w-created",
        "--auth",
        "--contract",
        "--migration",
        "--changelog",
    ],
    ["work-order", "affirm-impact", "w-created", "--note", "  \u00e9 padded  "],
    ["work-order", "affirm-impact", "w-created", "--note="],
    ["work-order", "affirm-impact", "nope", "--contract"],
    # amend-boundary (the project of w-amend* has a path with files in it)
    [
        "work-order",
        "amend-boundary",
        "w-amend",
        "--module-boundary",
        "core/a.py, tests",
        "--reason",
        AMEND_WHY,
    ],
    ["work-order", "amend-boundary", "w-amend", "--reason", AMEND_WHY, "--module-boundary=tests"],
    [
        "work-order",
        "amend-boundary",
        "w-amend-bare",
        "--module-boundary",
        "docs, core",
        "--reason",
        AMEND_WHY,
    ],
    [
        "work-order",
        "amend-boundary",
        "w-amend",
        "--module-boundary",
        "docs, core/a.py",
        "--reason",
        AMEND_WHY,
    ],
    [
        "work-order",
        "amend-boundary",
        "w-amend",
        "--module-boundary",
        "core/zzz.py",
        "--reason",
        AMEND_WHY,
    ],
    [
        "work-order",
        "amend-boundary",
        "w-amend",
        "--module-boundary",
        "docs/caf\u00e9 menu.md.",
        "--reason",
        AMEND_WHY,
    ],
    ["work-order", "amend-boundary", "w-amend", "--module-boundary", ", ,", "--reason", AMEND_WHY],
    [
        "work-order",
        "amend-boundary",
        "w-amend",
        "--module-boundary",
        "docs",
        "--reason",
        "too short",
    ],
    ["work-order", "amend-boundary", "w-amend", "--module-boundary", " ", "--reason", AMEND_WHY],
    ["work-order", "amend-boundary", "nope", "--module-boundary", "docs", "--reason", AMEND_WHY],
    # carry-over (w-carry is a "documentation" work order: the type Rust can create a work order of;
    # the ids it creates differ between runs, so these compare with the ids normalised)
    [
        "work-order",
        "carry-over",
        "w-carry",
        "--task",
        "c1",
        "--title",
        "Moved",
        "--reason",
        CARRY_WHY,
    ],
    [
        "work-order",
        "carry-over",
        "w-carry",
        "--task",
        "c1",
        "--task=c2",
        "--title=Two",
        "--reason",
        CARRY_WHY,
    ],
    [
        "work-order",
        "carry-over",
        "w-carry",
        "--reason",
        CARRY_WHY,
        "--title",
        "Caf\u00e9 \u2014 'x'",
        "--task",
        "c3",
    ],
    [
        "work-order",
        "carry-over",
        "w-carry",
        "--task",
        "c1",
        "--task",
        "c2",
        "--task",
        "c3",
        "--title",
        "T",
        "--reason",
        CARRY_WHY,
    ],
    [
        "work-order",
        "carry-over",
        "w-carry",
        "--task",
        "c1",
        "--title",
        "T",
        "--reason",
        "too short",
    ],
    [
        "work-order",
        "carry-over",
        "w-carry",
        "--task",
        "c1",
        "--task",
        "nope",
        "--title",
        "T",
        "--reason",
        CARRY_WHY,
    ],
    [
        "work-order",
        "carry-over",
        "w-carry",
        "--task",
        "c-done",
        "--title",
        "T",
        "--reason",
        CARRY_WHY,
    ],
    # a task a carry record names is refused with where it went, whatever its row says: d1 reads
    # open (its row was never updated), d2 was recorded by a carry before entries named a destination
    [
        "work-order",
        "carry-over",
        "w-carried",
        "--task",
        "d1",
        "--title",
        "T",
        "--reason",
        CARRY_WHY,
    ],
    [
        "work-order",
        "carry-over",
        "w-carried",
        "--task",
        "d3",
        "--task",
        "d1",
        "--title",
        "T",
        "--reason",
        CARRY_WHY,
    ],
    [
        "work-order",
        "carry-over",
        "w-carried",
        "--task",
        "d2",
        "--title",
        "T",
        "--reason",
        CARRY_WHY,
    ],
    # the record keeps what an earlier carry moved (the second carry from one work order)
    [
        "work-order",
        "carry-over",
        "w-carried",
        "--task",
        "d4",
        "--title",
        "Later",
        "--reason",
        "a different reason, also long enough",
    ],
    ["work-order", "carry-over", "nope", "--task", "c1", "--title", "T", "--reason", CARRY_WHY],
    ["work-order", "carry-over", "w-created", "--task", "x", "--title", "T", "--reason", CARRY_WHY],
    # artifact: the ones that are stored (the answers that go to standard error are Python's)
    ["work-order", "artifact", "w-created", "api_contract"],
    ["work-order", "artifact", "w-created", "eval", "--instance", "unit"],
    ["work-order", "artifact", "w-created", "eval", "--instance=unit"],
    ["work-order", "artifact", "w-created", "review_verdict"],
    ["work-order", "artifact", "w-created", "report", "--instance", "crlf"],
    ["work-order", "artifact", "w-created", "report", "--instance", "empty"],
    ["work-order", "artifact", "w-created", "context"],
]

#: Lines Rust must decline (exit 78, nothing printed, nothing written): argparse reads them
#: differently or refuses them, so Python answers.
DECLINED = [
    ["work-order", "block", "w-created"],  # --reason is required (Python: usage error, exit 2)
    ["work-order", "block", "w-created", "--rea", "x"],  # an abbreviation
    ["work-order", "block", "w-created", "--reason", "a", "--reason", "b"],
    ["work-order", "block", "w-created", "--reason", "-x"],  # a value that begins with a dash
    ["work-order", "block", "w-created", "--reason"],
    ["work-order", "block", "w-created", "--reason", "x", "--home", "elsewhere"],
    ["work-order", "block", "--reason", "x"],
    ["work-order", "unblock", "w-blocked-old", "--reason", "x"],
    ["work-order", "unblock", "w-blocked-old", "w-created"],
    ["work-order", "review", "w-progress", "-h"],
    ["work-order", "review", "w-progress", "--note"],
    ["work-order", "set-order", "w-created", "-5"],  # argparse reads it as a number
    ["work-order", "set-order", "w-created", "+5"],
    ["work-order", "set-order", "w-created", "5.0"],
    ["work-order", "set-order", "w-created", "abc"],
    ["work-order", "set-order", "w-created", "99999999999999999999"],
    ["work-order", "set-order", "w-created"],
    ["work-order", "add-dep", "w-created"],
    ["work-order", "remove-dep", "w-created", "w-progress", "w-spare"],
    ["work-order", "delete", "w-created"],  # --reason is required
    ["work-order", "delete", "w-created", "--reason", "-x"],
    ["work-order", "affirm-impact", "w-created", "--auth", "--auth"],
    ["work-order", "affirm-impact", "w-created", "--auth=1"],
    ["work-order", "affirm-impact", "w-created", "--chan"],
    ["work-order", "affirm-impact", "w-created", "--note", "-x"],
    ["work-order", "artifact", "w-created"],
    ["work-order", "artifact", "w-created", "eval", "--instance"],
    ["work-order", "amend-boundary", "w-amend", "--reason", AMEND_WHY],  # boundary is required
    ["work-order", "amend-boundary", "w-amend", "--module-boundary", "docs"],  # so is the reason
    ["work-order", "amend-boundary", "w-amend", "--module", "docs", "--reason", AMEND_WHY],
    ["work-order", "amend-boundary", "w-amend", "--module-boundary", "-x", "--reason", AMEND_WHY],
    # carry-over: argparse reads these differently, and a "feature" work order cannot be created here
    [
        "work-order",
        "carry-over",
        "w-carry",
        "--title",
        "T",
        "--reason",
        CARRY_WHY,
    ],  # --task is required
    ["work-order", "carry-over", "w-carry", "--task", "c1", "--reason", CARRY_WHY],
    ["work-order", "carry-over", "w-carry", "--task", "c1", "--title", "T"],
    ["work-order", "carry-over", "w-carry", "--tas", "c1", "--title", "T", "--reason", CARRY_WHY],
    [
        "work-order",
        "carry-over",
        "w-carry",
        "--task",
        "c1",
        "--title",
        "T",
        "--title",
        "U",
        "--reason",
        CARRY_WHY,
    ],
    ["work-order", "carry-over", "w-carry", "--task", "-c1", "--title", "T", "--reason", CARRY_WHY],
    [
        "work-order",
        "carry-over",
        "w-progress",
        "--task",
        "t-pending",
        "--title",
        "T",
        "--reason",
        CARRY_WHY,
    ],
    # a project with no registered path: Python judges against its own source root
    [
        "work-order",
        "amend-boundary",
        "w-created",
        "--module-boundary",
        "docs",
        "--reason",
        AMEND_WHY,
    ],
    # the answers Python gives on standard error or by raising
    ["work-order", "artifact", "w-created", "bogus_kind"],
    ["work-order", "artifact", "w-created", "eval"],  # only the "unit" instance is stored
    ["work-order", "artifact", "nope", "api_contract"],
    ["work-order", "artifact", "w-created", "decision_request"],  # nothing stored
]


def _timestamps(text: str) -> str:
    return re.sub(
        r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d+)?(\+00:00|Z)?", "<time>", text, flags=re.ASCII
    )


def _template(root: Path) -> Path:
    """A home migrated by Python and seeded with a work order in each phase."""
    home = root / "template"
    (home / "userprofile").mkdir(parents=True)
    # Every shipped migration, released or not: Python leaves such a database alone and says
    # nothing. (One behind by an unreleased migration makes every Python command warn on
    # standard error, which Rust cannot print, so Rust declines it: see the migration test.)
    created = _ds(
        ["--home", str(home), "migrate", "init"],
        home,
        DS_FORCE_PYTHON="1",
        DREAM_STUDIO_APPLY_UNRELEASED="1",
    )
    assert created.returncode == 0, created.stderr.decode()
    stamp = "2029-12-01T00:00:00+00:00"
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        conn.execute(
            "INSERT INTO business_projects (project_id, name, description, status, created_at,"
            " updated_at) VALUES (?, 'P', 'what it is for', 'active', ?, ?)",
            (P1, stamp, stamp),
        )
        conn.execute(
            "INSERT INTO business_milestones (milestone_id, project_id, title, description,"
            " status, created_at, updated_at, order_index)"
            " VALUES ('m1', ?, 'M', 'what it delivers', 'pending', ?, ?, 1)",
            (P1, stamp, stamp),
        )
        for work_order_id, (status, blocked_from) in WORK_ORDERS.items():
            conn.execute(
                "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id,"
                " title, status, created_at, description, work_order_type, updated_at,"
                " last_updated_at, blocked_from_status)"
                " VALUES (?, ?, 'm1', ?, ?, ?, 'a work order', 'feature', ?, ?, ?)",
                (
                    work_order_id,
                    P1,
                    f"Work order {work_order_id}",
                    status,
                    stamp,
                    stamp,
                    "2029-12-01 00:00:00",
                    blocked_from,
                ),
            )
        conn.execute(
            "INSERT INTO work_order_dependencies (work_order_id, depends_on_id, created_at)"
            " VALUES ('w-progress', 'w-closed', ?)",
            (stamp,),
        )
        for task_id, work_order_id, status in TASKS:
            conn.execute(
                "INSERT INTO business_tasks (task_id, work_order_id, project_id, title,"
                " description, status, created_at, updated_at, acceptance_criteria)"
                " VALUES (?, ?, ?, ?, 'a task', ?, ?, ?, 'it works')",
                (task_id, work_order_id, P1, f"Task {task_id}", status, stamp, stamp),
            )
        for work_order_id, kind, instance, content in ARTIFACTS:
            conn.execute(
                "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key,"
                " content, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (work_order_id, kind, instance, content, stamp, stamp),
            )
    # A project with a path that holds files, for amend-boundary (the path is shared by the two
    # homes the comparison copies: amend-boundary only reads it).
    project_dir = root / "project"
    for rel in ("core/a.py", "core/b.py", "docs/readme.md", "docs/caf\u00e9 menu.md", "tests/t.py"):
        target = project_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n", encoding="utf-8")
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        conn.execute(
            "INSERT INTO business_projects (project_id, name, description, status, created_at,"
            " updated_at, project_path) VALUES ('p2', 'P2', 'with a path', 'active', ?, ?, ?)",
            (stamp, stamp, str(project_dir)),
        )
        conn.execute(
            "INSERT INTO business_milestones (milestone_id, project_id, title, description,"
            " status, created_at, updated_at, order_index)"
            " VALUES ('m2', 'p2', 'M', 'what it delivers', 'pending', ?, ?, 1)",
            (stamp, stamp),
        )
        for work_order_id, description in (
            ("w-amend", "Do it.\n\nModule boundary: core/a.py, docs."),
            ("w-amend-bare", "a work order with no clause"),
        ):
            conn.execute(
                "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id,"
                " title, status, created_at, description, work_order_type, updated_at,"
                " last_updated_at) VALUES (?, 'p2', 'm2', ?, 'in_progress', ?, ?, 'feature',"
                " ?, ?)",
                (work_order_id, work_order_id, stamp, description, stamp, "2029-12-01 00:00:00"),
            )
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        conn.execute(
            "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
            " status, created_at, description, work_order_type, updated_at, last_updated_at)"
            " VALUES ('w-carry', ?, 'm1', 'Work order w-carry', 'in_progress', ?, 'a work order',"
            " 'documentation', ?, ?)",
            (P1, stamp, stamp, "2029-12-01 00:00:00"),
        )
        for task_id, status in (
            ("c1", "pending"),
            ("c2", "in_progress"),
            ("c3", "pending"),
            ("c4", "pending"),
            ("c-done", "complete"),
        ):
            conn.execute(
                "INSERT INTO business_tasks (task_id, work_order_id, project_id, title,"
                " description, status, created_at, updated_at, acceptance_criteria)"
                " VALUES (?, 'w-carry', ?, ?, 'a task', ?, ?, ?, 'it works')",
                (task_id, P1, f"Task {task_id} \u00e9", status, stamp, stamp),
            )
    # A work order an earlier carry moved tasks out of: the record names d1 (its row still reads
    # open, as before the projection fix) and d2 (an entry that predates per-entry destinations).
    carried_record = json.dumps(
        {
            "reason": "an earlier carry, long enough to weigh",
            "carried_to": "w-elsewhere",
            "carried_from": "w-carried",
            "moved": [
                {
                    "from_task_id": "d1",
                    "to_task_id": "e1",
                    "title": "Task d1",
                    "carried_to": "w-elsewhere",
                    "reason": "an earlier carry, long enough to weigh",
                },
                {"from_task_id": "d2", "to_task_id": "e2", "title": "Task d2"},
            ],
            "recorded_at": stamp,
        },
        indent=2,
    )
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        conn.execute(
            "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title,"
            " status, created_at, description, work_order_type, updated_at, last_updated_at)"
            " VALUES ('w-carried', ?, 'm1', 'Work order w-carried', 'in_progress', ?,"
            " 'a work order', 'documentation', ?, ?)",
            (P1, stamp, stamp, "2029-12-01 00:00:00"),
        )
        for task_id, status in (
            ("d1", "pending"),
            ("d2", "deleted"),
            ("d3", "pending"),
            ("d4", "pending"),
            ("d5", "pending"),
        ):
            conn.execute(
                "INSERT INTO business_tasks (task_id, work_order_id, project_id, title,"
                " description, status, created_at, updated_at, acceptance_criteria)"
                " VALUES (?, 'w-carried', ?, ?, 'a task', ?, ?, ?, 'it works')",
                (task_id, P1, f"Task {task_id}", status, stamp, stamp),
            )
        conn.execute(
            "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key,"
            " content, created_at, updated_at) VALUES ('w-carried', 'report', 'carry_over', ?, ?, ?)",
            (carried_record, stamp, stamp),
        )
    # Everything in the main file, nothing in a -wal beside it, before it is copied.
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return home


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    return _template(tmp_path_factory.mktemp("wo-template"))


def _copy(template: Path, to: Path) -> Path:
    shutil.copytree(template, to)
    return to


def _spool_files(home: Path) -> dict[str, list]:
    """The events in the spool, ids and times normalised, in a stable order."""
    out: dict[str, list] = {}
    for state in ("spool", "processing", "processed", "failed"):
        events = []
        for path in sorted((home / "events" / state).glob("*.json")):
            event = json.loads(path.read_text(encoding="utf-8"))
            event.pop("event_id", None)
            events.append(json.loads(_timestamps(json.dumps(event, sort_keys=True))))
        out[state] = sorted(events, key=lambda e: json.dumps(e, sort_keys=True))
    return out


def left_behind(home: Path) -> dict:
    """What a command leaves: the rows it may touch and the events in the spool."""
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        conn.row_factory = sqlite3.Row
        rows = {
            table: [
                {k: _timestamps(str(r[k])) for k in r.keys()}
                for r in conn.execute(f"SELECT * FROM {table} ORDER BY {order}")
            ]
            for table, order in (
                ("business_work_orders", "work_order_id"),
                ("business_tasks", "task_id"),
                ("business_work_order_artifacts", "work_order_id, kind, instance_key"),
                ("work_order_dependencies", "work_order_id, depends_on_id"),
                ("business_canonical_events", "event_id"),
            )
        }
    return {"rows": rows, "spool": _spool_files(home)}


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _anon_text(data: bytes) -> str:
    """Output with the ids a run mints (and the eight-character prefix it prints) hidden."""
    text = _UUID.sub("<id>", data.decode("utf-8"))
    return re.sub(r"to [0-9a-f]{8};", "to <id>;", text)


def _stable(state: dict) -> dict:
    """`left_behind` with the minted ids hidden and the rows put in an order that does not
    depend on them."""
    out = json.loads(_UUID.sub("<id>", json.dumps(state, sort_keys=True)))
    for rows in out["rows"].values():
        rows.sort(key=lambda r: json.dumps(r, sort_keys=True))
    for events in out["spool"].values():
        events.sort(key=lambda r: json.dumps(r, sort_keys=True))
    return out


def fingerprint(home: Path) -> str:
    """Every file under the home, by name and content: a declined line must leave it as it was.

    Not counted: SQLite's `-shm` index, which any open of a WAL database (a read-only one too)
    creates, and an EMPTY `-wal`; neither holds data."""
    digest = hashlib.sha256()
    for path in sorted(p for p in home.rglob("*") if p.is_file()):
        if path.name.endswith("-shm") or (path.name.endswith("-wal") and path.stat().st_size == 0):
            continue
        digest.update(str(path.relative_to(home)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _line(home: Path, words: list[str]) -> list[str]:
    return ["--home", str(home), *words]


def _rust(rs_bin: Path, home: Path, words: list[str]) -> subprocess.CompletedProcess[bytes]:
    # Through `ds-rs ds` itself, so a refusal (exit 78, which the launcher would turn into
    # Python) cannot pass for agreement.
    return subprocess.run(
        [str(rs_bin), "ds", *_line(home, words)],
        env=_env(home),
        capture_output=True,
        timeout=300,
        check=False,
    )


def compare(tmp_path: Path, template: Path, words: list[str], rs_bin: Path) -> None:
    """Run `words` in Python and in Rust on identical homes; fail on any difference."""
    python_home = _copy(template, tmp_path / "py")
    rust_home = _copy(template, tmp_path / "rs")
    expected = _ds(_line(python_home, words), python_home, DS_FORCE_PYTHON="1")
    got = _rust(rs_bin, rust_home, words)
    assert got.returncode != ds_route.NOT_ROUTED, (words, got.stderr.decode())
    assert got.stderr == expected.stderr, (words, got.stderr, expected.stderr)
    assert got.returncode == expected.returncode, words
    if words[1] == "carry-over":
        # It creates a work order and tasks, whose ids differ between any two runs.
        assert _anon_text(got.stdout) == _anon_text(expected.stdout), (words, got.stdout)
        assert _stable(left_behind(rust_home)) == _stable(left_behind(python_home)), words
        return
    assert got.stdout == expected.stdout, (words, got.stdout, expected.stdout)
    assert left_behind(rust_home) == left_behind(python_home), words


def test_the_routed_commands_are_exactly_the_shapes_the_router_knows():
    assert {tuple(words[:2]) for words in ANSWERED} == set(ds_route.COMMAND_SHAPES)


@pytest.mark.parametrize("words", ANSWERED, ids=lambda w: " ".join(w)[:60])
def test_a_routed_command_answers_as_python_does(tmp_path, template, real_rs, words):
    compare(tmp_path, template, words, real_rs)


@pytest.mark.parametrize("words", DECLINED, ids=lambda w: " ".join(w)[:60])
def test_a_line_argparse_reads_differently_is_declined_before_anything_is_written(
    tmp_path, template, real_rs, words
):
    home = _copy(template, tmp_path / "h")
    before = fingerprint(home)
    got = _rust(real_rs, home, words)
    assert got.returncode == ds_route.NOT_ROUTED, got.stdout
    assert got.stdout == b""
    assert fingerprint(home) == before, "a declined line must not touch the home"


def test_a_declined_line_through_the_launcher_is_answered_by_python(tmp_path, template, real_rs):
    words = ["work-order", "set-order", "w-created", "-5"]
    python_home = _copy(template, tmp_path / "py")
    rust_home = _copy(template, tmp_path / "rs")
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    expected = _ds(_line(python_home, words), python_home, DS_FORCE_PYTHON="1")
    routed = _ds(_line(rust_home, words), rust_home, DS_RS_BIN=str(wrapper))
    assert (routed.stdout, routed.returncode) == (expected.stdout, expected.returncode)
    assert left_behind(rust_home) == left_behind(python_home)
    assert expected.returncode == 0 and b'"sequence_order": -5' in expected.stdout


@pytest.mark.parametrize(
    "words",
    [
        ["work-order", "block", "w-created", "--reason", "x"],
        ["work-order", "pushed", "w-review", "--note", "n"],
        ["work-order", "add-dep", "w-created", "w-progress"],
    ],
    ids=lambda w: w[1],
)
def test_a_routed_command_through_the_launcher_runs_rust_and_prints_what_python_prints(
    tmp_path, template, real_rs, words
):
    """`ds.py` itself: the Rust binary is called (a recording wrapper proves it) and the answer
    equals the forced-Python answer."""
    python_home = _copy(template, tmp_path / "py")
    rust_home = _copy(template, tmp_path / "rs")
    wrapper, log = recording_wrapper(tmp_path, real_rs)
    expected = _ds(_line(python_home, words), python_home, DS_FORCE_PYTHON="1")
    routed = _ds(_line(rust_home, words), rust_home, DS_RS_BIN=str(wrapper))
    assert len(log.read_text().splitlines()) == 1, "the launcher did not call the Rust binary"
    assert (routed.stdout, routed.returncode) == (expected.stdout, expected.returncode)
    assert left_behind(rust_home) == left_behind(python_home)


def test_a_python_carry_lock_holder_makes_a_rust_carry_wait(tmp_path, template, real_rs):
    """Rust and Python take the same lock file, so a carry in one language excludes a carry in the
    other: with Python holding it, a Rust carry writes nothing until it lets go, and then runs."""
    import time

    from core.verified_runs.filelock import exclusive

    home = _copy(template, tmp_path / "rs")
    db = home / "state" / "studio.db"
    lock = db.with_name(db.name + ".carry.lock")
    words = [
        "work-order",
        "carry-over",
        "w-carry",
        "--task",
        "c1",
        "--title",
        "Moved",
        "--reason",
        CARRY_WHY,
    ]
    before = left_behind(home)
    with exclusive(lock, 5.0, RuntimeError):
        proc = subprocess.Popen(
            [str(real_rs), "ds", *_line(home, words)],
            env=_env(home),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            time.sleep(2.0)
            assert proc.poll() is None, "the Rust carry did not wait for the Python holder"
            assert left_behind(home) == before, "the Rust carry wrote while Python held the lock"
        except BaseException:
            proc.kill()
            raise
    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 0, (out, err)
    document, _ = json.JSONDecoder().raw_decode(out.decode())
    assert document["ok"] is True
    assert left_behind(home) != before


def test_a_home_with_no_authority_is_left_to_python(tmp_path, real_rs):
    home = tmp_path / "bare"
    (home / "userprofile").mkdir(parents=True)
    got = _rust(real_rs, home, ["work-order", "unblock", "w"])
    assert got.returncode == ds_route.NOT_ROUTED and got.stdout == b""
    assert not (home / "state").exists(), "Rust must not create the authority"


def _forget_migration(home: Path, version: int) -> None:
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        conn.execute("DELETE FROM _schema_version WHERE version = ?", (version,))
    with sqlite3.connect(home / "state" / "studio.db") as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def test_a_database_python_would_migrate_or_warn_about_is_left_to_python(
    tmp_path, template, real_rs
):
    """Python on a database one migration behind either applies it (released) or skips it with a
    RuntimeWarning on standard error (unreleased), naming its own source file and line: neither
    can be reproduced, so Rust declines and leaves the file as it found it."""
    latest = max(int(p.name.split("_", 1)[0]) for p in MIGRATIONS.glob("[0-9]*.sql"))
    words = ["work-order", "unblock", "w-blocked-old"]

    behind = _copy(template, tmp_path / "behind")
    _forget_migration(behind, latest)
    oracle = _copy(behind, tmp_path / "oracle")
    said = _ds(_line(oracle, words), oracle, DS_FORCE_PYTHON="1")
    with sqlite3.connect(oracle / "state" / "studio.db") as conn:
        applied = conn.execute("SELECT MAX(version) FROM _schema_version").fetchone()[0]
    assert (
        applied == latest or b"Skipping live authority apply" in said.stderr
    ), "Python neither applied the migration nor warned: the premise of the decline is gone"

    before = fingerprint(behind)
    got = _rust(real_rs, behind, words)
    assert got.returncode == ds_route.NOT_ROUTED and got.stdout == b""
    assert fingerprint(behind) == before

    # Control: the same line on the intact authority is one Rust answers.
    control = tmp_path / "control"
    control.mkdir()
    compare(control, template, words, real_rs)


def test_a_changed_rust_answer_is_caught(tmp_path, template, real_rs):
    """Mutation check: a binary that prints one extra line must fail the comparison."""
    mutant, _log = recording_wrapper(tmp_path, real_rs, mutate=True)
    with pytest.raises(AssertionError):
        compare(tmp_path, template, ["work-order", "block", "w-created", "--reason", "x"], mutant)


def test_a_changed_row_is_caught(tmp_path, template, real_rs):
    """Mutation check: a command that is not the one Python ran leaves different rows."""
    python_home = _copy(template, tmp_path / "py")
    rust_home = _copy(template, tmp_path / "rs")
    _ds(
        _line(python_home, ["work-order", "block", "w-created", "--reason", "x"]),
        python_home,
        DS_FORCE_PYTHON="1",
    )
    got = _rust(real_rs, rust_home, ["work-order", "block", "w-created", "--reason", "y"])
    assert got.returncode == 0
    assert left_behind(rust_home) != left_behind(python_home)


def test_which_impl_names_the_shaped_commands():
    said = ds_route.resolve(["--home", "H", "work-order", "block", "w1", "--reason", "x"])
    assert said["command"] == "work-order block"
    shaped_wrong = ds_route.resolve(["work-order", "block", "w1", "--reason", "x", "--home", "H"])
    assert shaped_wrong["implementation"] == "python"
