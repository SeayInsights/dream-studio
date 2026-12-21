"""The bench records what its reviewers TESTED, and a finding holds the work order.

WHY THIS FILE EXISTS. `convene()` asked the outstanding lanes and named a reviewer for
each; nothing carried an answer back. Then the operator's rule (2026-09-23): lanes use
Docker and run a real test, because that is the only thing that makes a lane better than
a hardcoded seat claiming something is wrong without testing it.

The first live convening of the reviewers against this surface returned twelve findings,
most reproduced by running code, and several are pinned here by name:
  - the record door recomputed scope, so a reviewer that answered exactly what it was
    dispatched was reported incomplete;
  - a later record silently replaced a finding with a pass;
  - a failed write (`stored=False`) still reported a complete review;
  - a mistyped work-order id recorded a "complete" review nothing would read;
  - 10 of 12 findings could not be filed as tasks, exited 0, and held nothing.

The sandbox is faked in most tests -- a container per test would make this file minutes
long -- and exercised against the real engine in `test_lane_sandbox.py`.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from core.config.sqlite_bootstrap import bootstrap_database
from core.gates.round_table import assignments, convene
from core.work_orders import review_answers as ra
from core.work_orders.review_answers import (
    ARTIFACT_KIND,
    LANE_VERDICTS,
    MISSION_LANE_ID,
    MISSION_REVIEW_CLIENTS,
    apply_mission_lane_client_gate,
    dispatch_review_round,
    file_findings_as_tasks,
    finding_as_task,
    open_findings,
    record_answers,
    record_dispatch,
    recorded_answers,
    review_status,
    validate_answers,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Credentials issued by each dispatch in this module, so recording helpers can present
#: the one issued to the reviewer they record for -- as a real reviewer must.
_ISSUED: dict = {}


def _issuing(fn):
    def wrapper(*args, **kwargs):
        doc = fn(*args, **kwargs)
        _ISSUED.update(doc.get("credentials") or {})
        return doc

    return wrapper


record_dispatch = _issuing(record_dispatch)

PROJECT_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
WO_ID = "dddddddd-dddd-dddd-dddd-dddddddddddd"
NOW = "2026-09-23T00:00:00+00:00"
REVIEWER = "review-claim-integrity"
OTHER = "review-access-and-reach"
LANES = ["lane-one", "lane-two"]
IMAGE = "ds-review:fake"
FAILS = {"command": "python -m pytest /tmp/t.py -q", "exit_code": 1}
HOLDS = {"command": "python -m pytest tests/unit/test_x.py -q", "exit_code": 0}
REAL_TEST = "TEST-CHECK: tests/unit/test_review_answers.py::test_two_reviewers_answers_coexist"
#: The real `evidence-referee` lane requires prove_the_break (its own question IS "does
#: reverting the fix turn the check red"), so a `pass` on it -- unlike the fake lanes
#: above -- must carry this alongside its reproduction. exit_code differs from HOLDS's
#: own so the two are never read as the same outcome.
REFEREE_COUNTERFACTUAL = {
    "command": "git stash && python -m pytest tests/unit/test_x.py -q",
    "exit_code": 1,
}
#: The fake lanes' ownership, declared the way the registry declares the real ones.
OWNED = {
    REVIEWER: {"lane-one", "lane-two"},
    OTHER: {"lane-nine"},
    "seat:Chair and verdict owner": {"chair-lane"},
    "seat:Freshly Added Seat": {"new-lane"},
    "review-finding-integrity": {"evidence-referee"},
}


def _up():
    return True, "fake engine"


def _faithful(image, repro, **kwargs):
    """A sandbox in which every reproduction reproduces exactly as reported."""
    run = {"exit_code": repro["exit_code"], "output_sha256": "x", "output_tail": "ok"}
    return True, run, "reproduced"


def _record(db, reviewer, answers, **kw):
    kw.setdefault("available", _up)
    kw.setdefault("verify", _faithful)
    kw.setdefault("credential", _ISSUED.get(reviewer))
    return record_answers(WO_ID, reviewer, answers, db_path=db, **kw)


def _dispatch(db, slots=None, force_new_round=False):
    slots = slots or [{"reviewer": REVIEWER, "seat": "Claim integrity", "lanes": LANES}]
    return record_dispatch(
        WO_ID,
        sha="a" * 40,
        image=IMAGE,
        change_set=["x.py"],
        assignments=slots,
        db_path=db,
        ownership=OWNED,
        force_new_round=force_new_round,
    )


@pytest.fixture
def db(tmp_path):
    db_path = tmp_path / "state" / "studio.db"
    db_path.parent.mkdir(parents=True)
    bootstrap_database(db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO business_projects (project_id, name, description, status,"
            " project_path, created_at, updated_at)"
            " VALUES (?, 'Test Project', 'desc', 'active', ?, ?, ?)",
            (PROJECT_ID, str(tmp_path), NOW, NOW),
        )
        conn.execute(
            "INSERT INTO business_work_orders"
            " (work_order_id, project_id, milestone_id, title, description, status,"
            " work_order_type, created_at, updated_at)"
            " VALUES (?, ?, NULL, 'WO-REVIEW-ANSWERS', 'desc', 'in_progress',"
            " 'infrastructure', ?, ?)",
            (WO_ID, PROJECT_ID, NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


@pytest.fixture
def fake_committed_paths(monkeypatch):
    """Isolate fake-SHA dispatch tests from git while preserving production fail-closed behavior."""
    monkeypatch.setattr(ra, "committed_review_paths", lambda *_a, **_kw: ["x.py"])


# ── dispatch_review_round: the orchestration ds_review_dispatch (MCP) reuses ────


def test_dispatch_review_round_raises_for_an_unknown_work_order(db, monkeypatch):
    from core.gates import lane_sandbox

    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    with pytest.raises(ValueError, match="no work order"):
        dispatch_review_round("wo-does-not-exist", repo_root=REPO_ROOT, db_path=db)


def test_dispatch_review_round_raises_when_docker_is_unavailable(db, monkeypatch):
    from core.gates import lane_sandbox

    monkeypatch.setattr(lane_sandbox, "docker_available", lambda: (False, "docker not found"))
    with pytest.raises(RuntimeError, match="docker not found"):
        dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)


def test_dispatch_review_round_records_a_real_round_and_issues_credentials(
    db, monkeypatch, fake_committed_paths, reviewer_catalog
):
    """Docker and git are faked; convene() and record_dispatch() run for real against
    this repo's own round table and the fixture's real work order."""
    from core.gates import lane_sandbox

    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    monkeypatch.setattr(lane_sandbox, "resolve_sha", lambda ref, *, repo_root: "a" * 40)
    monkeypatch.setattr(lane_sandbox, "build_image", lambda sha, *, repo_root: "ds-review:fake")

    doc = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)

    assert doc["stored"] is True
    assert doc["sha"] == "a" * 40
    assert doc["image"] == "ds-review:fake"
    assert doc["round"] == 1
    assert doc["credentials"], "a real convening of this repo's bench must name reviewers"
    # Every credential is a real hex token, matching record_dispatch's own scheme.
    for token in doc["credentials"].values():
        assert len(token) == 32
        int(token, 16)  # raises ValueError if not hex


def test_dispatch_review_round_builds_the_lane_image_from_the_work_orders_own_project(
    db, monkeypatch, tmp_path, fake_committed_paths
):
    """The bug, reported directly: ds_review_dispatch built a container whose
    /workspace was Dream Studio's own repo for a work order belonging to a DIFFERENT
    project -- no git repository inside it at all for that project's code, so every
    finding would be about the wrong codebase. The fixture's own project_path IS
    tmp_path (see the `db` fixture above) -- that must be what resolve_sha/build_image
    receive, not REPO_ROOT, even though REPO_ROOT is still what convene()'s REGISTRY
    lookup gets (canonical/review_lanes.yml has no equivalent under tmp_path)."""
    from core.gates import lane_sandbox

    captured_sha_root = {}
    captured_build_root = {}
    captured_convene_kwargs = {}

    monkeypatch.setattr(lane_sandbox, "docker_available", _up)

    def _fake_resolve_sha(ref, *, repo_root):
        captured_sha_root["repo_root"] = repo_root
        return "a" * 40

    def _fake_build_image(sha, *, repo_root):
        captured_build_root["repo_root"] = repo_root
        return "ds-review:fake"

    monkeypatch.setattr(lane_sandbox, "resolve_sha", _fake_resolve_sha)
    monkeypatch.setattr(lane_sandbox, "build_image", _fake_build_image)

    from core.gates.round_table import convene as _real_convene

    def _spy_convene(**kwargs):
        captured_convene_kwargs.update(kwargs)
        return _real_convene(**kwargs)

    monkeypatch.setattr("core.gates.round_table.convene", _spy_convene)

    doc = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)

    assert captured_sha_root["repo_root"] == tmp_path
    assert captured_build_root["repo_root"] == tmp_path
    assert captured_convene_kwargs["repo_root"] == REPO_ROOT
    assert captured_convene_kwargs["change_root"] == tmp_path
    assert doc["stored"] is True


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def _make_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "file.txt").write_text("x", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def test_dispatch_ignores_uncommitted_files_absent_from_its_image(db, monkeypatch, tmp_path):
    from core.gates import lane_sandbox
    from core.work_orders.delivery_boundary import record_delivery_boundary

    project = _make_repo(tmp_path / "reviewed")
    assert record_delivery_boundary(WO_ID, repo_root=project, db_path=db)["recorded"]
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE business_projects SET project_path = ? WHERE project_id = ?",
            (str(project), PROJECT_ID),
        )
    (project / "src.py").write_text("value = 1\n", encoding="utf-8")
    _git(project, "add", "src.py")
    _git(project, "commit", "-q", "-m", "change code")
    (project / "style.css").write_text("body { color: red; }\n", encoding="utf-8")

    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    monkeypatch.setattr(lane_sandbox, "build_image", lambda sha, *, repo_root: "ds-review:fake")
    doc = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)

    assert doc["change_set"] == ["src.py"]
    assert "style.css" not in doc["change_set"]
    asked = {lane for slot in doc["assignments"] for lane in slot["lanes"]}
    assert "design-system-conformance" not in asked


def test_cli_dispatch_passes_committed_paths_to_the_round_table(db, monkeypatch, tmp_path):
    from core.gates import round_table
    from core.work_orders.delivery_boundary import record_delivery_boundary
    from interfaces.cli.commands import review as cli_review

    project = _make_repo(tmp_path / "cli-reviewed")
    assert record_delivery_boundary(WO_ID, repo_root=project, db_path=db)["recorded"]
    (project / "src.py").write_text("value = 1\n", encoding="utf-8")
    _git(project, "add", "src.py")
    _git(project, "commit", "-q", "-m", "change code")
    (project / "style.css").write_text("body {}\n", encoding="utf-8")
    monkeypatch.setattr(cli_review, "_db_path", lambda *a, **k: db)
    seen = {}

    def convene(**kwargs):
        seen["paths"] = kwargs["paths"]
        seen["registry_root"] = kwargs["repo_root"]
        seen["change_root"] = kwargs["change_root"]
        return {"lanes": [], "status": "unchecked"}

    def dispatch(args, report, paths, **kwargs):
        seen["dispatch_paths"] = paths
        seen["sha"] = kwargs["sha"]
        seen["dispatch_change_root"] = kwargs["change_root"]
        return 0

    monkeypatch.setattr(round_table, "convene", convene)
    monkeypatch.setattr(cli_review, "_dispatch", dispatch)
    args = argparse.Namespace(
        repo=None,
        pr=None,
        dispatch=True,
        work_order=WO_ID,
        no_detectors=True,
        seat=None,
        lane_id=None,
        all_seats=False,
    )
    assert cli_review.dispatch(args, source_root=REPO_ROOT, dream_studio_home=None) == 0
    assert seen["paths"] == ["src.py"]
    assert seen["dispatch_paths"] == ["src.py"]
    assert seen["registry_root"] == REPO_ROOT
    assert seen["change_root"] == project
    assert seen["dispatch_change_root"] == project
    assert (
        seen["sha"]
        == subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=project,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        ).stdout.strip()
    )


def test_cli_dispatch_reports_committed_scope_failure(db, monkeypatch, tmp_path, capsys):
    from interfaces.cli.commands import review as cli_review

    monkeypatch.setattr(cli_review, "_db_path", lambda *a, **k: db)
    monkeypatch.setattr(cli_review, "_review_sha", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(
        ra,
        "committed_review_paths",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Git diff unavailable")),
    )
    args = argparse.Namespace(
        repo=None,
        pr=None,
        dispatch=True,
        work_order=WO_ID,
        no_detectors=True,
        seat=None,
        lane_id=None,
        all_seats=False,
    )

    assert cli_review.dispatch(args, source_root=tmp_path, dream_studio_home=None) == 2
    assert "ds review --dispatch: Git diff unavailable" in capsys.readouterr().err


def test_cli_dispatch_builds_image_from_work_order_project(db, monkeypatch, tmp_path, capsys):
    from core.gates import lane_sandbox
    from interfaces.cli.commands import review as cli_review

    project = _make_repo(tmp_path / "image-reviewed")
    seen = {}
    monkeypatch.setattr(lane_sandbox, "docker_available", _up)

    def build(sha, *, repo_root):
        seen["image_root"] = repo_root
        return IMAGE

    def record(*args, **kwargs):
        seen["record_project_root"] = kwargs["project_root"]
        return {"stored": True}

    monkeypatch.setattr(lane_sandbox, "build_image", build)
    monkeypatch.setattr(ra, "record_dispatch", record)
    monkeypatch.setattr(cli_review, "_tree_is_dirty", lambda *_a: False)
    args = argparse.Namespace(work_order=WO_ID, force_new_round=True, pr=None)
    assert (
        cli_review._dispatch(
            args,
            {"lanes": []},
            ["src.py"],
            db_path=db,
            repo_root=REPO_ROOT,
            change_root=project,
            sha="a" * 40,
        )
        == 0
    )
    assert seen == {"image_root": project, "record_project_root": project}
    assert '"stored": true' in capsys.readouterr().out


def test_dispatch_review_round_corrects_a_mistagged_client_from_the_resolved_root(
    db, monkeypatch, tmp_path, fake_committed_paths
):
    """THE ROUND-TABLE BUG, end to end. The work order's project declares a project_path
    that is a worktree checked out under a review tool's own directory for a one-off
    inspection -- the operator's own reported case, ``round-table/_reviews/plat-roundtable``
    -- while the repository that worktree actually branches from is Fulcrum's. Before this
    fix the project sat on no client (or the SeayInsights default) forever, because nothing
    ever looked past the worktree's own path; dispatching a review is the one live moment a
    real root gets resolved, and it must now correct the tag rather than leave it guessed.
    """
    from core.gates import lane_sandbox

    from core.clients import mutations as client_mutations

    fulcrum_repo = _make_repo(tmp_path / "Fulcrum" / "platform")
    review_session = tmp_path / "round-table" / "_reviews" / "plat-roundtable"
    review_session.parent.mkdir(parents=True)
    _git(fulcrum_repo, "worktree", "add", "-q", "-b", "pr-under-review", str(review_session))

    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "UPDATE business_projects SET project_path = ? WHERE project_id = ?",
            (str(review_session), PROJECT_ID),
        )
        conn.commit()
        before = conn.execute(
            "SELECT client_id FROM business_projects WHERE project_id = ?", (PROJECT_ID,)
        ).fetchone()
    finally:
        conn.close()
    assert before[0] is None, "precondition: the project starts with no client on record"

    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    monkeypatch.setattr(lane_sandbox, "resolve_sha", lambda ref, *, repo_root: "a" * 40)
    monkeypatch.setattr(lane_sandbox, "build_image", lambda sha, *, repo_root: "ds-review:fake")

    # assign_project_client emits an event and runs a projection tick against whatever DB
    # `DREAM_STUDIO_DB_PATH` resolves to (a session-wide tmp DB, not this test's own `db`
    # fixture) -- captured here, the same way the rest of this module and
    # tests/unit/test_clients_engine.py verify a client assignment, rather than relying on
    # that second, unrelated database to materialize it.
    assigns = []
    monkeypatch.setattr(
        client_mutations,
        "assign_project_client",
        lambda **kw: assigns.append(kw) or {"ok": True},
    )

    dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)

    assert assigns == [
        {"project_id": PROJECT_ID, "client_id": "fulcrum", "attribution_status": "backfill"}
    ], "the dispatch must tag the project by the repository the worktree branches from"


def test_dispatch_review_round_does_not_retag_a_project_already_on_a_non_default_client(
    db, monkeypatch, tmp_path, fake_committed_paths
):
    """Round-table also reviews Dream Studio's OWN pull requests -- the case a blanket
    directory-prefix mapping would flip the other way. A project already carrying an
    explicit, non-default client must survive a dispatch unchanged even when the resolved
    root would suggest something else, because nothing here can tell a deliberate
    reassignment from a stale guess."""
    from core.gates import lane_sandbox
    from core.clients import mutations as client_mutations

    fulcrum_repo = _make_repo(tmp_path / "Fulcrum" / "platform")
    review_session = tmp_path / "round-table" / "_reviews" / "plat-roundtable"
    review_session.parent.mkdir(parents=True)
    _git(fulcrum_repo, "worktree", "add", "-q", "-b", "pr-under-review", str(review_session))

    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "UPDATE business_projects SET project_path = ?, client_id = 'hypershift'"
            " WHERE project_id = ?",
            (str(review_session), PROJECT_ID),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    monkeypatch.setattr(lane_sandbox, "resolve_sha", lambda ref, *, repo_root: "a" * 40)
    monkeypatch.setattr(lane_sandbox, "build_image", lambda sha, *, repo_root: "ds-review:fake")

    assigns = []
    monkeypatch.setattr(
        client_mutations,
        "assign_project_client",
        lambda **kw: assigns.append(kw) or {"ok": True},
    )

    dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)

    assert assigns == [], "an explicit non-default client must never be silently reassigned"


def test_dispatch_review_round_raises_clearly_when_no_project_root_resolves(db, monkeypatch):
    """A declared project_path that does not exist on disk must refuse with a clear
    reason, not silently fall back to reviewing Dream Studio's own tree -- the exact
    substitution the reported bug made."""
    from core.gates import lane_sandbox

    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "UPDATE business_projects SET project_path = ? WHERE project_id = ?",
            (str(Path(str(db)).parent / "does-not-exist"), PROJECT_ID),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError, match="no reviewable project root"):
        dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)


def test_dispatch_review_round_is_idempotent_on_an_unchanged_commit(
    db, monkeypatch, fake_committed_paths
):
    """A retried ds_review_dispatch call (the http_mcp connector's old 30s read timeout
    against a Docker build that legitimately takes minutes) must not stack a second
    round, rebuild the image, or mint credentials nobody will ever collect -- the exact
    bug this test used to assert WAS the correct behavior."""
    from core.gates import lane_sandbox

    build_calls = []
    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    monkeypatch.setattr(lane_sandbox, "resolve_sha", lambda ref, *, repo_root: "a" * 40)

    def _build(sha, *, repo_root):
        build_calls.append(sha)
        return "ds-review:fake"

    monkeypatch.setattr(lane_sandbox, "build_image", _build)

    first = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)
    second = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)
    assert second["round"] == first["round"]
    assert second["already_dispatched"] is True
    assert second["credentials"] == {}
    assert len(build_calls) == 1, "the retry must not rebuild the image"


def test_dispatch_review_round_force_new_round_mints_a_fresh_one(
    db, monkeypatch, fake_committed_paths
):
    from core.gates import lane_sandbox

    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    monkeypatch.setattr(lane_sandbox, "resolve_sha", lambda ref, *, repo_root: "a" * 40)
    monkeypatch.setattr(lane_sandbox, "build_image", lambda sha, *, repo_root: "ds-review:fake")

    first = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)
    second = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db, force_new_round=True)
    assert second["round"] == first["round"] + 1
    assert "already_dispatched" not in second
    # A fresh round issues fresh credentials -- the old ones are not reusable.
    if first["credentials"] and second["credentials"]:
        first_reviewer = next(iter(first["credentials"]))
        if first_reviewer in second["credentials"]:
            assert second["credentials"][first_reviewer] != first["credentials"][first_reviewer]


# ── run_review_command: the orchestration ds_review_run (MCP) reuses ───────────


def test_run_review_command_raises_when_no_dispatch_is_recorded(db):
    with pytest.raises(ValueError, match="no dispatch recorded"):
        ra.run_review_command(WO_ID, "echo hi", db_path=db)


def test_run_review_command_raises_when_docker_is_unavailable(db, monkeypatch):
    from core.gates import lane_sandbox

    _dispatch(db)
    monkeypatch.setattr(lane_sandbox, "docker_available", lambda: (False, "docker not found"))
    with pytest.raises(RuntimeError, match="docker not found"):
        ra.run_review_command(WO_ID, "echo hi", db_path=db)


def test_run_review_command_runs_in_the_dispatched_image(db, monkeypatch):
    from core.gates import lane_sandbox

    _dispatch(db)
    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    captured = {}

    def _fake_run_in_lane(image, command, **kwargs):
        captured["image"] = image
        captured["command"] = command
        captured.update(kwargs)
        return {"command": command, "exit_code": 0, "timed_out": False, "output_tail": "ok"}

    monkeypatch.setattr(lane_sandbox, "run_in_lane", _fake_run_in_lane)

    result = ra.run_review_command(WO_ID, "python -m pytest -q", db_path=db)

    assert captured["image"] == IMAGE
    assert captured["command"] == "python -m pytest -q"
    assert captured["repo_root"] == db.parent.parent
    assert captured["sha"] == "a" * 40
    assert result["exit_code"] == 0


def test_run_review_command_raises_on_docker_infrastructure_failure(db, monkeypatch):
    from core.gates import lane_sandbox

    _dispatch(db)
    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    monkeypatch.setattr(
        lane_sandbox,
        "run_in_lane",
        lambda *a, **k: {
            "docker_error": True,
            "exit_code": None,
            "output_tail": "Unable to find image",
        },
    )
    with pytest.raises(RuntimeError, match="Unable to find image"):
        ra.run_review_command(WO_ID, "true", db_path=db)


def test_cli_run_rebuilds_a_pruned_image_from_the_work_order_project(db, monkeypatch, capsys):
    from core.gates import lane_sandbox
    from interfaces.cli.commands.review import _run_in_lane

    _dispatch(db)
    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    calls = []

    def run(image, command, **kwargs):
        calls.append((image, command, kwargs))
        return {"output_tail": "ok\n", "exit_code": 0, "timed_out": False}

    monkeypatch.setattr(lane_sandbox, "run_in_lane", run)
    assert _run_in_lane(argparse.Namespace(work_order=WO_ID, run="true"), db_path=db) == 0
    assert calls == [(IMAGE, "true", {"repo_root": db.parent.parent, "sha": "a" * 40})]
    assert "ok" in capsys.readouterr().out


def test_cli_run_reports_a_docker_failure_as_an_infrastructure_error(db, monkeypatch):
    from core.gates import lane_sandbox
    from interfaces.cli.commands.review import _run_in_lane

    _dispatch(db)
    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    monkeypatch.setattr(
        lane_sandbox,
        "run_in_lane",
        lambda *a, **k: {
            "output_tail": "Docker failed",
            "exit_code": None,
            "timed_out": False,
            "docker_error": True,
        },
    )
    assert _run_in_lane(argparse.Namespace(work_order=WO_ID, run="true"), db_path=db) == 2


# ── shape: the contract's own refusals ──────────────────────────────────────


def _shape(answers):
    return validate_answers(answers, reviewer=REVIEWER, assigned_lanes=LANES)


def test_a_reviewer_may_not_answer_a_lane_it_was_not_dispatched():
    accepted, refused = _shape([{"lane": "elsewhere", "verdict": "cannot-tell", "why": "x"}])
    assert accepted == []
    assert "was not dispatched this lane" in refused[0]["reason"]
    assert "lane-one" in refused[0]["reason"], "the refusal names what it DOES own"


@pytest.mark.parametrize("verdict", ["pass", "finding"])
def test_a_tested_verdict_without_a_reproduction_is_refused(verdict):
    """A LANE TESTS. A pass or finding from reading alone is the hardcoded-seat claim the
    lanes replaced; the only honest verdict without a run is cannot-tell."""
    _accepted, refused = _shape(
        [{"lane": "lane-one", "verdict": verdict, "evidence": "a.py:1", "why": "read it"}]
    )
    assert "must carry a reproduction" in refused[0]["reason"]
    assert "cannot-tell" in refused[0]["reason"]


def test_a_reproduction_must_report_an_integer_exit_code():
    _accepted, refused = _shape(
        [
            {
                "lane": "lane-one",
                "verdict": "pass",
                "reproduction": {"command": "true", "exit_code": True},
            }
        ]
    )
    assert "integer exit_code" in refused[0]["reason"]


def test_a_finding_with_no_evidence_is_refused():
    _accepted, refused = _shape([{"lane": "lane-one", "verdict": "finding", "reproduction": FAILS}])
    assert "opinion" in refused[0]["reason"]


def test_cannot_tell_needs_no_reproduction_and_is_kept_as_itself():
    accepted, refused = _shape(
        [{"lane": "lane-one", "verdict": "cannot-tell", "why": "would need the deploy logs"}]
    )
    assert refused == []
    assert accepted[0]["verdict"] == "cannot-tell"
    assert "cannot-tell" in LANE_VERDICTS


def test_cannot_tell_may_say_what_was_needed_in_evidence_as_the_contract_says():
    """The contract pointed reviewers at `evidence` for this and the code required `why`
    -- found by the claim-integrity seat. Either field now carries it."""
    accepted, refused = _shape(
        [{"lane": "lane-one", "verdict": "cannot-tell", "evidence": "needed the prod DB"}]
    )
    assert refused == [] and accepted


def test_cannot_tell_with_nothing_said_is_refused():
    _accepted, refused = _shape([{"lane": "lane-one", "verdict": "cannot-tell"}])
    assert "what would have been needed" in refused[0]["reason"]


def test_an_unknown_verdict_is_refused_naming_the_set():
    _accepted, refused = _shape([{"lane": "lane-one", "verdict": "lgtm"}])
    for verdict in LANE_VERDICTS:
        assert verdict in refused[0]["reason"]


def test_the_same_lane_answered_twice_is_refused_once():
    accepted, refused = _shape(
        [
            {"lane": "lane-one", "verdict": "finding", "evidence": "a", "reproduction": FAILS},
            {"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS},
        ]
    )
    assert [a["verdict"] for a in accepted] == ["finding"]
    assert "answered twice" in refused[0]["reason"]


def test_declare_is_kept_so_the_route_the_contract_names_is_reachable():
    """The claim-integrity seat found `declare` read by finding_as_task and stripped by
    validation -- a route only a test could reach."""
    accepted, _ = _shape(
        [
            {
                "lane": "lane-one",
                "verdict": "finding",
                "evidence": "a.py:1",
                "reproduction": FAILS,
                "declare": "readability judgment; no query or test decides it",
            }
        ]
    )
    assert accepted[0]["declare"].startswith("readability")


def test_environment_gap_is_kept_when_given():
    """The CONTRACT asks a reviewer to name what a divergent reproduction environment
    could not show (release#361's Docker-vs-Deployment-controller miss) -- validate
    this optional field survives shape-checking the same way declare/resolves_with do,
    rather than being silently dropped as an unrecognized key."""
    accepted, _ = _shape(
        [
            {
                "lane": "lane-one",
                "verdict": "pass",
                "reproduction": HOLDS,
                "environment_gap": "ran in plain Docker; no Deployment controller here to"
                " race kubectl scale against, so this cannot rule out the dump-before-stop"
                " ordering under a real cluster",
            }
        ]
    )
    assert accepted[0]["environment_gap"].startswith("ran in plain Docker")


def test_environment_gap_is_absent_when_not_given():
    """Most lanes, most of the time -- an empty/omitted environment_gap must not appear
    as a stray empty-string key on every stored answer."""
    accepted, _ = _shape([{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    assert "environment_gap" not in accepted[0]


# ── method_requirements: the four investigation techniques ─────────────────
#
# Four techniques made a recent round of reviews effective and lived only in reviewers'
# heads: enumerate every paired site before answering a shared-predicate question, prove
# a guard's break with a counterfactual rather than trusting it reads right, fetch a
# tool's own current docs rather than answer from memory, verify every cited record by
# opening it. A lane opts into zero or more via `method_requirements:`
# (canonical/review_lanes.yml); these tests hold the enforcement side in isolation, with
# a fake lane and an injected requirements map so they say nothing about which of the
# real 26 lanes require what -- that lives in tests/unit/test_review_lane_methods.py and
# in the registry itself.


def _shape_methods(answers, requirements):
    return validate_answers(
        answers, reviewer=REVIEWER, assigned_lanes=LANES, method_requirements=requirements
    )


def test_a_lane_with_no_method_requirements_is_unaffected():
    """THE NO-REGRESSION GUARANTEE. A lane absent from method_requirements -- which is
    every lane before this feature, and every lane since that genuinely needs none of the
    four -- validates exactly as it did before this existed. Omitting the keyword
    entirely (as every pre-existing call in this file does) must behave identically."""
    with_kwarg = _shape_methods(
        [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}], {}
    )
    without_kwarg = _shape([{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    assert with_kwarg == without_kwarg
    accepted, refused = with_kwarg
    assert refused == []
    assert "paired_sites" not in accepted[0]
    assert "counterfactual" not in accepted[0]


def test_enumerate_paired_sites_refuses_a_single_site():
    """The whole point is checking siblings -- one site, however well documented, is the
    one the diff already touched."""
    _accepted, refused = _shape_methods(
        [
            {
                "lane": "lane-one",
                "verdict": "cannot-tell",
                "why": "needs the prod logs",
                "paired_sites": ["app/auth.py:393"],
            }
        ],
        {"lane-one": ["enumerate_paired_sites"]},
    )
    assert "enumerate_paired_sites" in refused[0]["reason"]
    assert "paired_sites" in refused[0]["reason"]


def test_enumerate_paired_sites_accepts_two_or_more():
    accepted, refused = _shape_methods(
        [
            {
                "lane": "lane-one",
                "verdict": "cannot-tell",
                "why": "needs the prod logs",
                "paired_sites": ["app/auth.py:393", "app/auth.py:409"],
            }
        ],
        {"lane-one": ["enumerate_paired_sites"]},
    )
    assert refused == []
    assert accepted[0]["paired_sites"] == ["app/auth.py:393", "app/auth.py:409"]


def test_prove_the_break_refuses_a_pass_with_no_counterfactual():
    """A pass that only ever re-runs the happy path never showed what breaking the guard
    looks like."""
    _accepted, refused = _shape_methods(
        [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}],
        {"lane-one": ["prove_the_break"]},
    )
    assert "prove_the_break" in refused[0]["reason"]
    assert "counterfactual" in refused[0]["reason"]


def test_prove_the_break_refuses_a_counterfactual_identical_to_the_reproduction():
    """A counterfactual that behaves exactly like the guarded case proves nothing broke."""
    _accepted, refused = _shape_methods(
        [
            {
                "lane": "lane-one",
                "verdict": "pass",
                "reproduction": HOLDS,
                "counterfactual": {"command": "mutate the guard", "exit_code": HOLDS["exit_code"]},
            }
        ],
        {"lane-one": ["prove_the_break"]},
    )
    assert "identical" in refused[0]["reason"]


def test_prove_the_break_accepts_a_distinct_counterfactual():
    accepted, refused = _shape_methods(
        [
            {
                "lane": "lane-one",
                "verdict": "pass",
                "reproduction": HOLDS,
                "counterfactual": {"command": "mutate the guard", "exit_code": 1},
            }
        ],
        {"lane-one": ["prove_the_break"]},
    )
    assert refused == []
    assert accepted[0]["counterfactual"] == {"command": "mutate the guard", "exit_code": 1}


def test_prove_the_break_does_not_apply_to_a_finding():
    """A finding's own reproduction already IS the demonstrated break -- a failing
    command. Nothing more is asked of it."""
    accepted, refused = _shape_methods(
        [{"lane": "lane-one", "verdict": "finding", "evidence": "a.py:1", "reproduction": FAILS}],
        {"lane-one": ["prove_the_break"]},
    )
    assert refused == []
    assert accepted[0]["verdict"] == "finding"


def test_fetch_authoritative_docs_refuses_with_no_docs_consulted():
    _accepted, refused = _shape_methods(
        [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}],
        {"lane-one": ["fetch_authoritative_docs"]},
    )
    assert "fetch_authoritative_docs" in refused[0]["reason"]
    assert "docs_consulted" in refused[0]["reason"]


def test_fetch_authoritative_docs_accepts_a_named_source():
    accepted, refused = _shape_methods(
        [
            {
                "lane": "lane-one",
                "verdict": "pass",
                "reproduction": HOLDS,
                "docs_consulted": ["https://docs.python.org/3/library/tarfile.html#pax-headers"],
            }
        ],
        {"lane-one": ["fetch_authoritative_docs"]},
    )
    assert refused == []
    assert accepted[0]["docs_consulted"] == [
        "https://docs.python.org/3/library/tarfile.html#pax-headers"
    ]


def test_verify_cited_records_refuses_when_evidence_cites_nothing_confirmed():
    _accepted, refused = _shape_methods(
        [
            {
                "lane": "lane-one",
                "verdict": "finding",
                "evidence": "see WO 48bd8ab3's precedent",
                "reproduction": FAILS,
            }
        ],
        {"lane-one": ["verify_cited_records"]},
    )
    assert "verify_cited_records" in refused[0]["reason"]
    assert "citations_verified" in refused[0]["reason"]


def test_verify_cited_records_is_not_asked_of_an_answer_with_no_evidence():
    """A pass with no prose cites nothing, so there is nothing to confirm."""
    accepted, refused = _shape_methods(
        [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}],
        {"lane-one": ["verify_cited_records"]},
    )
    assert refused == []
    assert "citations_verified" not in accepted[0]


def test_verify_cited_records_accepts_a_named_confirmation():
    accepted, refused = _shape_methods(
        [
            {
                "lane": "lane-one",
                "verdict": "finding",
                "evidence": "see WO 48bd8ab3's precedent",
                "reproduction": FAILS,
                "citations_verified": ["opened WO 48bd8ab3, confirmed the filtered key"],
            }
        ],
        {"lane-one": ["verify_cited_records"]},
    )
    assert refused == []
    assert accepted[0]["citations_verified"] == ["opened WO 48bd8ab3, confirmed the filtered key"]


def test_several_required_methods_name_every_gap_at_once():
    """A partial submission shows everything missing in one pass, the same courtesy
    `test_multiple_problems_all_appear_in_one_raised_message` holds for the registry."""
    _accepted, refused = _shape_methods(
        [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}],
        {"lane-one": ["enumerate_paired_sites", "prove_the_break", "fetch_authoritative_docs"]},
    )
    reason = refused[0]["reason"]
    assert "enumerate_paired_sites" in reason
    assert "prove_the_break" in reason
    assert "fetch_authoritative_docs" in reason


def test_method_requirements_on_one_lane_does_not_bleed_into_another():
    accepted, refused = _shape_methods(
        [
            {"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS},
            {"lane": "lane-two", "verdict": "pass", "reproduction": HOLDS},
        ],
        {"lane-one": ["prove_the_break"]},
    )
    assert [r["lane"] for r in refused] == ["lane-one"]
    assert [a["lane"] for a in accepted] == ["lane-two"]


def test_record_answers_defaults_method_requirements_from_the_real_registry(db):
    """Not validate_answers in isolation -- the plumbing. Nothing in this test injects a
    requirements map, so record_answers must load it from the real registry itself
    (`lane_method_requirements`): `a-test-that-cannot-fail` requires prove_the_break
    there, and a live `pass` with no counterfactual against it must be refused exactly as
    the unit tests above refuse a fake lane told the same thing directly."""
    record_dispatch(
        WO_ID,
        sha="a" * 40,
        image=IMAGE,
        change_set=["x.py"],
        assignments=[{"reviewer": REVIEWER, "seat": "s", "lanes": ["a-test-that-cannot-fail"]}],
        db_path=db,
        ownership={REVIEWER: {"a-test-that-cannot-fail"}},
    )
    result = _record(
        db,
        REVIEWER,
        [{"lane": "a-test-that-cannot-fail", "verdict": "pass", "reproduction": HOLDS}],
    )
    assert result["accepted"] == []
    assert any("prove_the_break" in r["reason"] for r in result["refused"]), result["refused"]


# ── the submission-level refusals ───────────────────────────────────────────


def test_an_unknown_work_order_is_refused(db):
    result = record_answers("no-such-wo", REVIEWER, [], db_path=db, available=_up)
    assert "no work order" in result["refused_submission"]


def test_answers_before_any_dispatch_are_refused(db):
    result = _record(db, REVIEWER, [])
    assert "no dispatch is recorded" in result["refused_submission"]


def test_a_reviewer_dispatched_nothing_is_refused(db):
    _dispatch(db)
    assert "dispatched no lane" in _record(db, OTHER, [])["refused_submission"]


def test_docker_down_records_nothing(db):
    """No fallback to trust: a reproduction the door cannot run is not recorded."""
    _dispatch(db)
    result = _record(
        db,
        REVIEWER,
        [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}],
        available=lambda: (False, "engine not running"),
    )
    assert "cannot re-run reproductions" in result["refused_submission"]
    assert recorded_answers(WO_ID, db_path=db) == []


def test_a_reproduction_that_does_not_reproduce_is_refused(db):
    _dispatch(db)

    def liar_caught(image, repro):
        return False, {"exit_code": 0}, "re-run exited 0, the reviewer reported 1"

    result = _record(
        db,
        REVIEWER,
        [{"lane": "lane-one", "verdict": "finding", "evidence": "x", "reproduction": FAILS}],
        verify=liar_caught,
    )
    assert result["accepted"] == []
    assert "reviewer reported 1" in result["refused"][0]["reason"]
    assert open_findings(WO_ID, db_path=db) == []


def test_a_pruned_image_that_cannot_be_rebuilt_refuses_the_answer(db):
    _dispatch(db)

    def cannot_run(image, repro):
        raise RuntimeError("image build failed")

    result = _record(
        db,
        REVIEWER,
        [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}],
        verify=cannot_run,
    )
    assert result["accepted"] == []
    assert "image build failed" in result["refused"][0]["reason"]
    assert recorded_answers(WO_ID, db_path=db) == []


def test_the_door_reruns_in_the_rounds_image(db):
    _dispatch(db)
    seen = []

    def spy(image, repro):
        seen.append((image, repro["command"]))
        return _faithful(image, repro)

    _record(
        db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}], verify=spy
    )
    assert seen == [(IMAGE, HOLDS["command"])]


# ── recording ───────────────────────────────────────────────────────────────


def test_answering_exactly_what_was_dispatched_is_complete(db):
    """Three reviewers independently found the door recomputing scope over the whole
    bench, so a reviewer that answered its one dispatched lane got complete=false and
    exit 1. The record is held to the dispatch, not to a recomputation."""
    _dispatch(db, [{"reviewer": REVIEWER, "seat": "s", "lanes": ["lane-one"]}])
    result = _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    assert result["unanswered"] == []
    assert result["complete"] is True


def test_a_partial_submission_reports_what_is_still_unanswered(db):
    _dispatch(db)
    result = _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    assert result["unanswered"] == ["lane-two"]
    assert result["complete"] is False


def test_a_write_that_did_not_land_is_not_a_complete_review(db, monkeypatch):
    """`stored` was returned and read by nothing: against an older table layout the door
    exited 0, complete=True, having written 0 rows."""
    _dispatch(db, [{"reviewer": REVIEWER, "seat": "s", "lanes": ["lane-one"]}])
    import core.work_orders.artifacts as artifacts

    monkeypatch.setattr(artifacts, "set_wo_artifact", lambda *a, **k: False)
    result = _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    assert result["stored"] is False
    assert result["complete"] is False


def test_a_later_pass_resolves_a_finding_visibly_rather_than_erasing_it(db):
    """A later record used to REPLACE the reviewer's document, so a finding simply
    vanished. Now every submission is kept and the pass names the round it resolved."""
    _dispatch(db)
    _record(
        db,
        REVIEWER,
        [{"lane": "lane-one", "verdict": "finding", "evidence": "a.py:1", "reproduction": FAILS}],
    )
    assert [f["lane"] for f in open_findings(WO_ID, db_path=db)] == ["lane-one"]

    _dispatch(db)  # round 2, after the fix
    _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])

    assert open_findings(WO_ID, db_path=db) == []
    [answer] = [a for a in recorded_answers(WO_ID, db_path=db) if a["lane"] == "lane-one"]
    assert answer["verdict"] == "pass"
    assert answer["resolves_finding_from_round"] == 1
    doc = ra._reviewer_doc(WO_ID, REVIEWER, db_path=db)
    assert len(doc["submissions"]) == 2, "the finding's submission is history, not overwritten"


def test_recorded_answers_carry_their_verified_run(db):
    _dispatch(db)
    _record(
        db,
        REVIEWER,
        [{"lane": "lane-two", "verdict": "finding", "evidence": "x.py:42", "reproduction": FAILS}],
    )
    [finding] = open_findings(WO_ID, db_path=db)
    assert finding["run"]["exit_code"] == 1
    assert finding["run"]["image"] == IMAGE


def test_lane_answers_do_not_collide_with_the_verify_verdict(db):
    from core.work_orders.artifacts import get_wo_artifact, set_wo_artifact

    set_wo_artifact(WO_ID, ARTIFACT_KIND, json.dumps({"round_table": {"seats": []}}), db_path=db)
    _dispatch(db)
    _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    assert [a["lane"] for a in recorded_answers(WO_ID, db_path=db)] == ["lane-one"]
    assert json.loads(get_wo_artifact(WO_ID, ARTIFACT_KIND, db_path=db))["round_table"] == {
        "seats": []
    }


def test_two_reviewers_answers_coexist(db):
    _dispatch(
        db,
        [
            {"reviewer": REVIEWER, "seat": "a", "lanes": ["lane-one"]},
            {"reviewer": OTHER, "seat": "b", "lanes": ["lane-nine"]},
        ],
    )
    _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    _record(db, OTHER, [{"lane": "lane-nine", "verdict": "pass", "reproduction": HOLDS}])
    assert {a["reviewer"] for a in recorded_answers(WO_ID, db_path=db)} == {REVIEWER, OTHER}


# ── the dispatch ────────────────────────────────────────────────────────────


def test_a_second_identical_dispatch_is_idempotent(db):
    first = _dispatch(db)
    second = _dispatch(db)
    assert first["round"] == 1
    assert second["round"] == 1
    assert second["already_dispatched"] is True
    assert second["credentials"] == {}


def test_force_new_round_mints_a_new_round_even_when_unchanged(db):
    assert _dispatch(db)["round"] == 1
    forced = record_dispatch(
        WO_ID,
        sha="a" * 40,
        image=IMAGE,
        change_set=["x.py"],
        assignments=[{"reviewer": REVIEWER, "seat": "Claim integrity", "lanes": LANES}],
        db_path=db,
        ownership=OWNED,
        force_new_round=True,
    )
    assert forced["round"] == 2
    assert "already_dispatched" not in forced


def test_an_open_finding_is_carried_into_the_next_round_even_off_scope(db):
    """A fix that moves the change to other files must not escape re-review: the lane
    holding the finding is dispatched again whether or not the new diff selects it."""
    _dispatch(db)
    _record(
        db,
        REVIEWER,
        [{"lane": "lane-two", "verdict": "finding", "evidence": "x", "reproduction": FAILS}],
    )
    doc = _dispatch(db, [{"reviewer": OTHER, "seat": "b", "lanes": ["lane-nine"]}])
    assert "lane-two" in ra.dispatched_lanes(doc, REVIEWER)
    assert doc["carried_open_findings"] == ["lane-two"]


# ── the work order is held by the finding itself ────────────────────────────


def test_no_dispatch_blocks(db):
    status = review_status(WO_ID, db_path=db)
    assert status["blocking"] is True
    assert "no review has been dispatched" in status["reasons"][0]


def test_an_unanswered_lane_blocks(db):
    _dispatch(db)
    _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    status = review_status(WO_ID, db_path=db)
    assert status["blocking"] is True
    assert status["unanswered"] == {REVIEWER: ["lane-two"]}


def test_an_unfilable_finding_blocks_exactly_as_hard_as_a_filed_one(db):
    """The mission finding: 10 of 12 findings could not be filed (no executable check yet),
    the command exited 0, and nothing held the work order. The finding holds it now,
    filed or not."""
    _dispatch(db)
    _record(
        db,
        REVIEWER,
        [
            {"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS},
            {"lane": "lane-two", "verdict": "finding", "evidence": "x", "reproduction": FAILS},
        ],
    )
    filed = file_findings_as_tasks(WO_ID, project_id=PROJECT_ID, db_path=db)
    assert filed["added"] == 0 and filed["unfiled"]
    status = review_status(WO_ID, db_path=db)
    assert status["blocking"] is True
    assert "1 open finding(s)" in status["reasons"]


def test_a_fully_answered_clean_round_does_not_block(db):
    _dispatch(db)
    _record(
        db,
        REVIEWER,
        [
            {"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS},
            {"lane": "lane-two", "verdict": "cannot-tell", "why": "needs prod traffic"},
        ],
    )
    status = review_status(WO_ID, db_path=db)
    assert status["blocking"] is False, status["reasons"]
    assert [c["lane"] for c in status["cannot_tell"]] == ["lane-two"], "reported, not hidden"


def test_the_chairs_lanes_are_reported_not_gated(db):
    _dispatch(
        db,
        [
            {"reviewer": REVIEWER, "seat": "a", "lanes": ["lane-one"]},
            {"reviewer": None, "seat": ra.CHAIR_SEAT, "lanes": ["chair-lane"]},
        ],
    )
    _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    status = review_status(WO_ID, db_path=db)
    assert status["blocking"] is False
    assert status["chair_lanes"] == ["chair-lane"]


# ── findings become work ────────────────────────────────────────────────────


def test_a_finding_is_titled_by_its_lane_not_by_its_wording():
    one = finding_as_task({"lane": "a-test-that-cannot-fail", "why": "tautology"})
    two = finding_as_task({"lane": "a-test-that-cannot-fail", "why": "can never go red"})
    assert one["title"] == two["title"]


def test_a_finding_carries_its_evidence_and_reproduction_into_the_task():
    task = finding_as_task(
        {
            "lane": "l",
            "evidence": "tests/unit/test_x.py:12 asserts True",
            "why": "tautological",
            "reviewer": "review-gate-and-test-integrity",
            "reproduction": FAILS,
        }
    )
    assert "tests/unit/test_x.py:12" in task["description"]
    assert FAILS["command"] in task["description"], "whoever fixes it can run it"


def test_a_findings_prose_never_arrives_as_a_declared_reason():
    """Found by this file in round one: prose routed into admission's `why` opened the
    enforce-or-declare door on length alone. A declaration is deliberate or absent."""
    plain = finding_as_task({"lane": "l", "why": "a long explanation " * 10, "evidence": "e"})
    assert plain["why"] is None
    declared = finding_as_task(
        {"lane": "l", "why": "w", "evidence": "e", "declare": "no check can"}
    )
    assert declared["why"] == "no check can"


def test_a_finding_with_an_executable_check_is_filed_once(db):
    _dispatch(db)
    _record(
        db,
        REVIEWER,
        [
            {
                "lane": "lane-two",
                "verdict": "finding",
                "evidence": "x.py:42",
                "reproduction": FAILS,
                "check": REAL_TEST,
            }
        ],
    )
    first = file_findings_as_tasks(WO_ID, project_id=PROJECT_ID, db_path=db)
    second = file_findings_as_tasks(WO_ID, project_id=PROJECT_ID, db_path=db)
    assert first["added"] == 1, first["unfiled"]
    assert second["added"] == 0, "re-review must not accumulate duplicate tasks"
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT title, acceptance_criteria FROM business_tasks WHERE work_order_id = ?",
            (WO_ID,),
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1 and "TEST-CHECK" in rows[0][1]


# ── the dispatch grouping ───────────────────────────────────────────────────


def test_assignments_group_the_outstanding_lanes_by_reviewer(reviewer_catalog):
    report = convene(run_detectors=False, all_seats=True)
    plan = assignments(report)
    assert len([a for a in plan if a["reviewer"]]) == 9
    assigned = [lane for slot in plan for lane in slot["lanes"]]
    assert sorted(assigned) == sorted(report["awaiting_judgment"])
    assert len(assigned) == len(set(assigned))


def test_the_chair_is_listed_with_no_reviewer_rather_than_dropped(reviewer_catalog):
    plan = assignments(convene(run_detectors=False, all_seats=True))
    [chair] = [a for a in plan if a["reviewer"] is None]
    assert chair["seat"] == "Chair and verdict owner" and chair["lanes"]


def test_a_detector_lane_is_not_assigned_to_a_reviewer():
    report = convene(run_detectors=False, all_seats=True)
    detectors = {e["lane"] for e in report["lanes"] if e["kind"] == "detector"}
    assert detectors
    assert not detectors & {ln for s in assignments(report) for ln in s["lanes"]}


def test_assignments_follow_the_reports_own_outstanding_set():
    report = convene(run_detectors=False, all_seats=True)
    report["awaiting_judgment"] = report["awaiting_judgment"][:2]
    assigned = [ln for s in assignments(report) for ln in s["lanes"]]
    assert sorted(assigned) == sorted(report["awaiting_judgment"])


# ── the CLI doors ───────────────────────────────────────────────────────────


def _cli(argv, home, monkeypatch, *, engine=True):
    """Drive the REAL parser and dispatcher, with the sandbox faked."""
    from core.gates import lane_sandbox
    from interfaces.cli.commands import review

    monkeypatch.setattr(lane_sandbox, "docker_available", lambda: (engine, "fake"))
    monkeypatch.setattr(lane_sandbox, "verify_reproduction", _faithful)
    parser = argparse.ArgumentParser(prog="ds")
    sub = parser.add_subparsers(dest="command", required=True)
    review.register(sub)
    if "--record" in argv and "--credential" not in argv and _ISSUED.get(REVIEWER):
        # The reviewer's credential, as the dispatcher would hand it over.
        argv = [*argv, "--credential", _ISSUED[REVIEWER]]
    args = parser.parse_args(["review", *argv])
    from pathlib import Path

    return review.dispatch(args, source_root=Path.cwd(), dream_studio_home=home)


@pytest.fixture
def home(db):
    return db.parent.parent  # <home>/state/studio.db


def test_cli_record_exits_0_on_a_complete_review(db, home, tmp_path, monkeypatch):
    _dispatch(db)
    f = tmp_path / "a.json"
    f.write_text(
        json.dumps(
            [
                {"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS},
                {"lane": "lane-two", "verdict": "cannot-tell", "why": "needs prod"},
            ]
        ),
        encoding="utf-8",
    )
    code = _cli(
        ["--record", str(f), "--reviewer", REVIEWER, "--work-order", WO_ID], home, monkeypatch
    )
    assert code == 0


def test_cli_record_exits_1_when_an_answer_is_refused(db, home, tmp_path, monkeypatch):
    _dispatch(db)
    f = tmp_path / "a.json"
    f.write_text(
        json.dumps(
            {
                "credential": _ISSUED.get(REVIEWER),
                "lanes": [{"lane": "lane-one", "verdict": "pass"}],
            }
        ),
        encoding="utf-8",
    )
    code = _cli(
        ["--record", str(f), "--reviewer", REVIEWER, "--work-order", WO_ID], home, monkeypatch
    )
    assert code == 1


def test_cli_record_with_a_missing_file_exits_2_not_a_traceback(home, monkeypatch, capsys):
    code = _cli(
        ["--record", "nope.json", "--reviewer", REVIEWER, "--work-order", WO_ID], home, monkeypatch
    )
    assert code == 2
    assert "cannot read" in capsys.readouterr().err


def test_cli_record_refuses_an_object_that_is_not_a_submission(db, home, tmp_path, monkeypatch):
    """It used to become an empty submission that overwrote the answer already recorded."""
    _dispatch(db)
    _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    f = tmp_path / "a.json"
    f.write_text(json.dumps({"verdicts": []}), encoding="utf-8")
    code = _cli(
        ["--record", str(f), "--reviewer", REVIEWER, "--work-order", WO_ID], home, monkeypatch
    )
    assert code == 2
    assert [a["lane"] for a in recorded_answers(WO_ID, db_path=db)] == ["lane-one"]


def test_cli_record_with_docker_down_exits_2(db, home, tmp_path, monkeypatch):
    _dispatch(db)
    f = tmp_path / "a.json"
    f.write_text(
        json.dumps(
            {
                "credential": _ISSUED.get(REVIEWER),
                "lanes": [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}],
            }
        ),
        encoding="utf-8",
    )
    code = _cli(
        ["--record", str(f), "--reviewer", REVIEWER, "--work-order", WO_ID],
        home,
        monkeypatch,
        engine=False,
    )
    assert code == 2


def test_cli_status_exits_1_while_the_review_blocks(db, home, monkeypatch):
    _dispatch(db)
    assert _cli(["--status", "--work-order", WO_ID], home, monkeypatch) == 1
    _record(
        db,
        REVIEWER,
        [
            {"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS},
            {"lane": "lane-two", "verdict": "pass", "reproduction": HOLDS},
        ],
    )
    assert _cli(["--status", "--work-order", WO_ID], home, monkeypatch) == 0


def test_cli_as_tasks_exits_1_when_a_finding_is_unfiled(db, home, monkeypatch):
    _dispatch(db)
    _record(
        db,
        REVIEWER,
        [{"lane": "lane-one", "verdict": "finding", "evidence": "x", "reproduction": FAILS}],
    )
    assert _cli(["--findings", "--as-tasks", "--work-order", WO_ID], home, monkeypatch) == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["--as-tasks"],
        ["--reviewer", REVIEWER],
        ["--status"],
        ["--run", "true"],
        ["--record", "a.json", "--work-order", WO_ID],
    ],
)
def test_cli_a_flag_without_its_companion_is_refused_not_ignored(argv, home, monkeypatch):
    assert _cli(argv, home, monkeypatch) == 2


def test_cli_dispatch_preview_returns_assignments_and_records_nothing(
    db, home, monkeypatch, capsys, reviewer_catalog
):
    code = _cli(["--dispatch", "--all", "--no-detectors"], home, monkeypatch)
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert len([a for a in out["assignments"] if a["reviewer"]]) == 9
    assert out["recorded"] is False
    assert ra.read_dispatch(WO_ID, db_path=db) is None


# ── the dispatch door is held to the registry ───────────────────────────────


def test_a_dispatch_may_not_hand_a_reviewer_another_seats_lane(db, reviewer_catalog):
    """Round two's access-and-reach finding, against the REAL registry: dispatching
    review-access-and-reach a Publication and provenance lane was accepted, and a verified
    pass on it recorded. Round one's widening had moved to this door, not closed."""
    with pytest.raises(ValueError, match="does not own supply-chain-and-provenance"):
        record_dispatch(
            WO_ID,
            sha="a" * 40,
            image=IMAGE,
            change_set=["x.py"],
            assignments=[
                {
                    "reviewer": "review-access-and-reach",
                    "seat": "Access and reach",
                    "lanes": ["authz-and-identity", "supply-chain-and-provenance"],
                }
            ],
            db_path=db,
        )
    assert ra.read_dispatch(WO_ID, db_path=db) is None, "a refused dispatch records nothing"


def test_the_registry_ownership_gives_every_lane_exactly_one_owner(reviewer_catalog):
    from core.gates.round_table import _lanes

    owned = ra.lane_ownership()
    every = [lane for lanes in owned.values() for lane in lanes]
    assert sorted(every) == sorted(str(ln["id"]) for ln in _lanes())
    assert len(every) == len(set(every))
    assert (
        "reviewer-s-reviewer" in owned["review-finding-integrity"]
    ), "an abstaining seat still owns its lane in later rounds"


def test_a_seat_with_no_compiled_reviewer_keeps_its_own_seat_and_blocks():
    """Round two, boundary-semantics: every reviewer-less lane was filed under the chair,
    whose lanes are not gated -- so a seat added before its agent compiled would have been
    waved through. It keeps its own seat, and nobody being able to answer it blocks."""
    report = {
        "awaiting_judgment": ["new-lane", "chair-lane"],
        "lanes": [
            {"lane": "new-lane", "seat": "Freshly Added Seat", "reviewer": None},
            {"lane": "chair-lane", "seat": ra.CHAIR_SEAT, "reviewer": None},
        ],
    }
    slots = {s["seat"]: s for s in assignments(report)}
    assert slots["Freshly Added Seat"]["lanes"] == ["new-lane"]
    assert slots[ra.CHAIR_SEAT]["lanes"] == ["chair-lane"]


def test_a_reviewerless_seat_that_is_not_the_chair_blocks_the_work_order(db):
    _dispatch(db, [{"reviewer": None, "seat": "Freshly Added Seat", "lanes": ["new-lane"]}])
    status = review_status(WO_ID, db_path=db)
    assert status["blocking"] is True
    assert status["unanswered"] == {"(no reviewer compiled for Freshly Added Seat)": ["new-lane"]}


def test_a_dispatch_against_no_work_order_is_refused_by_the_mechanism(db):
    """Round two, boundary-semantics: only the CLI handler checked, so any other caller
    could record a round against an id that names nothing."""
    with pytest.raises(ValueError, match="no work order"):
        record_dispatch(
            "no-such-wo",
            sha="a" * 40,
            image=IMAGE,
            change_set=["x.py"],
            assignments=[{"reviewer": REVIEWER, "seat": "s", "lanes": ["lane-one"]}],
            db_path=db,
            ownership=OWNED,
        )


# ── a finding resolves only when its own test goes green ────────────────────


def _world(exit_codes):
    """A sandbox where each command has one true exit code, as in a real image.

    `_faithful` echoes whatever is claimed, which would let any resolution through; this
    models the thing the door exists to check.
    """

    def verify(image, repro):
        actual = exit_codes.get(repro["command"], 0)
        run = {"exit_code": actual, "output_sha256": "x", "output_tail": ""}
        if actual != repro["exit_code"]:
            return False, run, f"re-run exited {actual}, the reviewer reported {repro['exit_code']}"
        return True, run, "reproduced"

    return verify


def _open_a_finding(db):
    _dispatch(db)
    _record(
        db,
        REVIEWER,
        [{"lane": "lane-one", "verdict": "finding", "evidence": "x.py:1", "reproduction": FAILS}],
        verify=_world({FAILS["command"]: 1}),
    )
    assert [f["lane"] for f in open_findings(WO_ID, db_path=db)] == ["lane-one"]


def test_a_vacuous_pass_does_not_resolve_a_finding_whose_test_still_fails(db):
    """Round three, access-and-reach: `true`, exit 0, under the reviewer's name closed a real
    open finding. The pass's own command held; the defect was untouched."""
    _open_a_finding(db)
    _dispatch(db)
    result = _record(
        db,
        REVIEWER,
        [
            {
                "lane": "lane-one",
                "verdict": "pass",
                "reproduction": {"command": "true", "exit_code": 0},
            }
        ],
        verify=_world({FAILS["command"]: 1, "true": 0}),
    )
    assert result["accepted"] == []
    assert "own reproduction now exits 0" in result["refused"][0]["reason"]
    assert [f["lane"] for f in open_findings(WO_ID, db_path=db)] == ["lane-one"]


def test_a_pass_resolves_a_finding_when_the_findings_test_now_passes(db):
    _open_a_finding(db)
    _dispatch(db)
    result = _record(
        db,
        REVIEWER,
        [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}],
        verify=_world({FAILS["command"]: 0, HOLDS["command"]: 0}),  # the fix landed
    )
    assert result["refused"] == [], result["refused"]
    assert open_findings(WO_ID, db_path=db) == []
    [answer] = [a for a in recorded_answers(WO_ID, db_path=db) if a["lane"] == "lane-one"]
    assert answer["resolution_run"]["command"] == FAILS["command"]


def test_a_later_cannot_tell_does_not_clear_a_finding(db):
    """Found probing round three's sibling: "I could not tell" displaced the finding and the
    work order unblocked. It is recorded against the lane, and the finding stays open."""
    _open_a_finding(db)
    # force_new_round=True: lane-one is already in this dispatch's own slot (LANES), so
    # a finding on it changes nothing record_dispatch would resolve differently --
    # redispatching it is correctly idempotent now. A deliberate new round is what this
    # test needs to set up "a LATER round's cannot-tell", not what happens by default.
    _dispatch(db, force_new_round=True)
    _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "cannot-tell", "why": "could not see"}])
    [still] = open_findings(WO_ID, db_path=db)
    assert still["lane"] == "lane-one" and still["cannot_tell_rounds"] == [2]
    status = review_status(WO_ID, db_path=db)
    assert status["blocking"] is True
    assert (
        REVIEWER not in status["unanswered"] or "lane-one" not in status["unanswered"][REVIEWER]
    ), "the cannot-tell still answers the lane this round"


def test_two_reviewerless_seats_do_not_share_ownership(db, monkeypatch):
    """Round three, boundary-semantics: ownership keyed by reviewer put every reviewer-less
    seat in one None bucket, so a new seat's lane could be dispatched under the chair.

    Ownership is DERIVED here, from a registry holding two seats with no compiled
    reviewer, because an injected mapping already keyed per seat cannot see the collapse:
    the first version of this test did exactly that and passed with the bug restored.
    """
    import core.gates.round_table as rt

    monkeypatch.setattr(
        rt,
        "_lanes",
        lambda repo_root=None: [
            {"id": "chair-lane", "seat": ra.CHAIR_SEAT},
            {"id": "new-lane", "seat": "Freshly Added Seat"},
        ],
    )

    def dispatch(seat, lane):
        return record_dispatch(
            WO_ID,
            sha="a" * 40,
            image=IMAGE,
            change_set=["x.py"],
            assignments=[{"reviewer": None, "seat": seat, "lanes": [lane]}],
            db_path=db,
        )

    with pytest.raises(ValueError, match="does not own new-lane"):
        dispatch(ra.CHAIR_SEAT, "new-lane")
    # And the right pairing is accepted, so the refusal above is about the seat, not a
    # guard that refuses every reviewer-less lane.
    assert dispatch("Freshly Added Seat", "new-lane")["stored"]


def test_the_registry_keys_the_chair_by_its_seat():
    owned = ra.lane_ownership()
    assert "chair-and-verdict-owner" in owned[f"seat:{ra.CHAIR_SEAT}"]
    assert None not in owned


# ── a stale reproduction: resolve with a test that discriminates the fix ────

OLD, NEW = "ds-review:before", "ds-review:after"
STALE = {"command": "sh old_harness.sh", "exit_code": 1}
REPLACEMENT = "python -m pytest tests/unit/test_fix.py -q"


def _images(table):
    """A sandbox keyed by (image, command): the same test can fail before a fix and pass
    after it, which is the only thing a replacement test is allowed to prove."""

    def verify(image, repro):
        actual = table.get((image, repro["command"]), 0)
        run = {"exit_code": actual, "output_sha256": "x", "output_tail": ""}
        return actual == repro["exit_code"], run, f"re-run exited {actual}"

    return verify


def _finding_at_old_then_round_two(db):
    record_dispatch(
        WO_ID,
        sha="1" * 40,
        image=OLD,
        change_set=[],
        ownership=OWNED,
        db_path=db,
        assignments=[{"reviewer": REVIEWER, "seat": "s", "lanes": ["lane-one"]}],
    )
    _record(
        db,
        REVIEWER,
        [{"lane": "lane-one", "verdict": "finding", "evidence": "e", "reproduction": STALE}],
        verify=_images({(OLD, STALE["command"]): 1}),
    )
    record_dispatch(
        WO_ID,
        sha="2" * 40,
        image=NEW,
        change_set=[],
        ownership=OWNED,
        db_path=db,
        assignments=[{"reviewer": REVIEWER, "seat": "s", "lanes": ["lane-one"]}],
    )


def _resolve(db, table, replacement=REPLACEMENT):
    return _record(
        db,
        REVIEWER,
        [
            {
                "lane": "lane-one",
                "verdict": "pass",
                "reproduction": HOLDS,
                "resolves_with": replacement,
            }
        ],
        verify=_images(table),
        ensure_image=lambda sha: OLD,
    )


def test_a_stale_finding_resolves_with_a_test_that_fails_before_and_passes_after(db):
    """Found recording round three: a finding's own reproduction crashed on a guard added
    since -- defect fixed, no way to show it -- so the finding could never resolve."""
    _finding_at_old_then_round_two(db)
    table = {
        (NEW, STALE["command"]): 1,  # the stale harness still crashes
        (OLD, REPLACEMENT): 1,  # the replacement fails where the finding was found
        (NEW, REPLACEMENT): 0,  # and passes now
    }
    result = _resolve(db, table)
    assert result["refused"] == [], result["refused"]
    assert open_findings(WO_ID, db_path=db) == []
    [answer] = [a for a in recorded_answers(WO_ID, db_path=db) if a["lane"] == "lane-one"]
    assert answer["resolution_run"]["kind"] == "replacement"
    assert answer["resolution_run"]["exit_code_before"] == 1


def test_replacement_rebuilds_the_old_image_from_the_work_orders_project(db, monkeypatch):
    from core.gates import lane_sandbox

    _finding_at_old_then_round_two(db)
    calls = []

    def build(sha, *, repo_root):
        calls.append((sha, repo_root))
        return OLD

    monkeypatch.setattr(lane_sandbox, "build_image", build)
    result = _record(
        db,
        REVIEWER,
        [
            {
                "lane": "lane-one",
                "verdict": "pass",
                "reproduction": HOLDS,
                "resolves_with": REPLACEMENT,
            }
        ],
        verify=_images({(NEW, STALE["command"]): 1, (OLD, REPLACEMENT): 1, (NEW, REPLACEMENT): 0}),
    )
    assert result["refused"] == []
    assert calls == [(OLD.split(":", 1)[1], db.parent.parent)]


def test_a_replacement_that_passes_before_the_fix_resolves_nothing(db):
    """`true` passes at both commits. A test that cannot tell the fix happened is the
    vacuous pass round three closed, re-entering through the replacement door."""
    _finding_at_old_then_round_two(db)
    result = _resolve(db, {(NEW, "true"): 0, (OLD, "true"): 0}, replacement="true")
    assert result["accepted"] == []
    assert "does not discriminate the fix" in result["refused"][0]["reason"]
    assert [f["lane"] for f in open_findings(WO_ID, db_path=db)] == ["lane-one"]


def test_a_replacement_that_still_fails_now_resolves_nothing(db):
    _finding_at_old_then_round_two(db)
    result = _resolve(db, {(OLD, REPLACEMENT): 1, (NEW, REPLACEMENT): 1})
    assert result["accepted"] == []
    assert "does not pass at this commit" in result["refused"][0]["reason"]


def test_merge_readiness_is_not_ready_while_the_lane_review_blocks(db, monkeypatch):
    """Round three, receiver's view: merge readiness read only the verify verdict.

    The verify verdict is made to say PASSED, so the lane review is the only thing that
    can make this not ready -- the first version had no verdict at all, was not ready for
    that reason, and passed with the lane check removed.
    """
    import core.gates.merge_readiness as mr

    monkeypatch.setattr(
        mr, "verdict_state", lambda wo, **k: {"state": "passed", "reason": None, "execution": None}
    )
    monkeypatch.setattr(mr, "execution_caveat", lambda execution: None)
    merge_readiness = mr.merge_readiness

    _dispatch(db)
    report = merge_readiness(work_order_id=WO_ID, db_path=db)
    assert report["ready"] is False
    assert report["lane_review"]["blocking"] is True
    assert "lane review still holds" in report["advice"]


# ── a replacement resolution is judged by the evidence-referee ──────────────


def test_a_replacement_resolution_holds_the_review_until_the_referee_has_seen_it(db):
    """Round four, access-and-reach: `grep -q resolves_with review_answers.py`
    discriminates the two commits through unrelated churn and closed a finding. The door
    proves a replacement DISCRIMINATES the fix; whether it is ABOUT the defect is the
    evidence-referee's judgment, so the review waits for it."""
    _finding_at_old_then_round_two(db)
    _resolve(db, {(NEW, STALE["command"]): 1, (OLD, REPLACEMENT): 1, (NEW, REPLACEMENT): 0})
    assert open_findings(WO_ID, db_path=db) == []

    status = review_status(WO_ID, db_path=db)
    assert status["blocking"] is True
    assert [a["lane"] for a in status["awaiting_referee"]] == ["lane-one"]
    assert any("evidence-referee" in r for r in status["reasons"])

    # The next round carries the referee lane to its owner, whatever relevance selects.
    doc = record_dispatch(
        WO_ID,
        sha="3" * 40,
        image="ds-review:third",
        change_set=[],
        ownership=OWNED,
        db_path=db,
        assignments=[{"reviewer": REVIEWER, "seat": "s", "lanes": ["lane-one"]}],
    )
    assert "evidence-referee" in ra.dispatched_lanes(doc, "review-finding-integrity")


def test_the_referee_answering_in_a_later_round_releases_it(db):
    _finding_at_old_then_round_two(db)
    _resolve(db, {(NEW, STALE["command"]): 1, (OLD, REPLACEMENT): 1, (NEW, REPLACEMENT): 0})
    record_dispatch(
        WO_ID,
        sha="3" * 40,
        image="ds-review:third",
        change_set=[],
        ownership=OWNED,
        db_path=db,
        assignments=[{"reviewer": REVIEWER, "seat": "s", "lanes": ["lane-one"]}],
    )
    _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    # HELD BEFORE THE REFEREE ANSWERS. Without this the test cannot fail: a "released"
    # assertion also passes when there was never a hold -- the evidence-referee killed the
    # whole mechanism in round five and this test stayed green.
    assert review_status(WO_ID, db_path=db)["awaiting_referee"], "no hold to release"
    _record(
        db,
        "review-finding-integrity",
        [
            {
                "lane": "evidence-referee",
                "verdict": "pass",
                "reproduction": HOLDS,
                "counterfactual": REFEREE_COUNTERFACTUAL,
            }
        ],
    )
    status = review_status(WO_ID, db_path=db)
    assert status["awaiting_referee"] == []
    assert status["blocking"] is False, status["reasons"]


def test_a_referee_answer_in_the_same_round_does_not_count(db):
    """Seen means answered AFTER the replacement: an answer in the same round may have been
    given before the replacement existed."""
    _finding_at_old_then_round_two(db)
    record_dispatch(
        WO_ID,
        sha="2" * 40,
        image=NEW,
        change_set=[],
        ownership=OWNED,
        db_path=db,
        assignments=[
            {"reviewer": REVIEWER, "seat": "s", "lanes": ["lane-one"]},
            {"reviewer": "review-finding-integrity", "seat": "f", "lanes": ["evidence-referee"]},
        ],
    )
    _record(
        db,
        "review-finding-integrity",
        [
            {
                "lane": "evidence-referee",
                "verdict": "pass",
                "reproduction": HOLDS,
                "counterfactual": REFEREE_COUNTERFACTUAL,
            }
        ],
    )
    _resolve(db, {(NEW, STALE["command"]): 1, (OLD, REPLACEMENT): 1, (NEW, REPLACEMENT): 0})
    assert [a["lane"] for a in review_status(WO_ID, db_path=db)["awaiting_referee"]] == ["lane-one"]


def test_a_referee_cannot_tell_does_not_release_a_replacement(db):
    """Round five, boundary-semantics: the hold checked only that the referee ANSWERED, so
    "I could not judge this" released it like a pass -- the cannot-tell bug of round
    three, one level up. Only a referee pass certifies a replacement."""
    _finding_at_old_then_round_two(db)
    _resolve(db, {(NEW, STALE["command"]): 1, (OLD, REPLACEMENT): 1, (NEW, REPLACEMENT): 0})
    record_dispatch(
        WO_ID,
        sha="3" * 40,
        image="ds-review:third",
        change_set=[],
        ownership=OWNED,
        db_path=db,
        assignments=[{"reviewer": REVIEWER, "seat": "s", "lanes": ["lane-one"]}],
    )
    _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    _record(
        db,
        "review-finding-integrity",
        [{"lane": "evidence-referee", "verdict": "cannot-tell", "why": "could not judge it"}],
    )
    status = review_status(WO_ID, db_path=db)
    assert [a["lane"] for a in status["awaiting_referee"]] == ["lane-one"]
    assert status["blocking"] is True


def test_a_later_plain_pass_does_not_erase_the_referee_requirement(db):
    """A plain pass on the same lane next round became the current answer and the
    replacement fell out of view -- the referee hold vanished without a judgment. Found
    writing the cannot-tell test, whose sibling had been passing for this wrong reason."""
    _finding_at_old_then_round_two(db)
    _resolve(db, {(NEW, STALE["command"]): 1, (OLD, REPLACEMENT): 1, (NEW, REPLACEMENT): 0})
    record_dispatch(
        WO_ID,
        sha="3" * 40,
        image="ds-review:third",
        change_set=[],
        ownership=OWNED,
        db_path=db,
        assignments=[{"reviewer": REVIEWER, "seat": "s", "lanes": ["lane-one"]}],
    )
    _record(db, REVIEWER, [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}])
    assert [a["lane"] for a in review_status(WO_ID, db_path=db)["awaiting_referee"]] == ["lane-one"]


# ── a name is not a reviewer ────────────────────────────────────────────────


def test_a_submission_without_the_issued_credential_is_refused(db):
    """Round five, access-and-reach: the referee hold was cleared by an answer submitted
    under the referee's typed name. Each dispatch now issues every reviewer a credential,
    and a submission is held to the one issued to the name it claims."""
    _dispatch(db)
    for wrong in (None, "not-the-credential"):
        result = _record(
            db,
            REVIEWER,
            [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}],
            credential=wrong,
        )
        assert "does not carry the credential" in result["refused_submission"]
    assert recorded_answers(WO_ID, db_path=db) == []


def test_one_seat_cannot_answer_with_another_seats_credential(db):
    _dispatch(
        db,
        [
            {"reviewer": REVIEWER, "seat": "a", "lanes": ["lane-one"]},
            {"reviewer": OTHER, "seat": "b", "lanes": ["lane-nine"]},
        ],
    )
    result = _record(
        db,
        REVIEWER,
        [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}],
        credential=_ISSUED[OTHER],
    )
    assert "does not carry the credential" in result["refused_submission"]


def test_credentials_are_hashed_at_rest_and_returned_once(db):
    doc = _dispatch(db)
    stored = ra.read_dispatch(WO_ID, db_path=db)
    assert "credentials" not in stored, "the plaintext must never reach the authority"
    token = doc["credentials"][REVIEWER]
    assert token not in json.dumps(stored)
    assert stored["credential_hashes"][REVIEWER] == ra._credential_hash(token)


def test_a_round_with_no_credential_on_record_fails_closed(db):
    """Round six, access-and-reach: the check was skipped when no hash existed, so a dispatch
    written before credentials -- or by any path but record_dispatch -- accepted any
    credential or none, exactly as if the mechanism did not exist."""
    from core.work_orders.artifacts import set_wo_artifact

    set_wo_artifact(
        WO_ID,
        ARTIFACT_KIND,
        json.dumps(
            {
                "round": 1,
                "sha": "a" * 40,
                "image": IMAGE,
                "assignments": [{"reviewer": REVIEWER, "seat": "s", "lanes": ["lane-one"]}],
            }
        ),
        instance_key=ra.DISPATCH_KEY,
        db_path=db,
    )
    for credential in (None, "made-up"):
        result = _record(
            db,
            REVIEWER,
            [{"lane": "lane-one", "verdict": "pass", "reproduction": HOLDS}],
            credential=credential,
        )
        assert "carries no credential" in result["refused_submission"]
    assert recorded_answers(WO_ID, db_path=db) == []


def test_a_credential_can_always_be_passed_on_the_command_line(db):
    """Found when the recording door re-ran a reviewer's pass in round six and it failed:
    credentials were url-safe tokens, which can begin with "-", and argparse reads
    `--credential -abc...` as a new option. Random, one dispatch in sixty-four -- so it
    passed for the reviewer and failed for the door."""
    import re

    for _ in range(64):
        for token in _dispatch(db)["credentials"].values():
            assert re.fullmatch(r"[0-9a-f]{32}", token), token


# ── a seat's pinned model is visible to a live dispatch ─────────────────────
#
# core.config.seat_providers lets an operator pin a seat to a specific model, and
# integrations.compiler.reviewers.resolve_seat_assignment() already bakes that into a
# COMPILED, INSTALLED subagent file. These tests hold the other half: a live, credentialed
# dispatch (record_dispatch/dispatch_review_round) must see the same pin, informationally
# -- it is metadata on the dispatch record, never something record_answers checks.
#
# _dispatch(db)'s default slot names a REAL seat ("Claim integrity") so lane_models()'s
# default (the real canonical/review_lanes.yml, via record_dispatch's own fallback) has
# something real to resolve -- these tests never pass models= explicitly.

REAL_SEAT = "Claim integrity"  # a real seat in canonical/review_lanes.yml


@pytest.fixture
def isolated_seat_pin_home(tmp_path, monkeypatch):
    """Seat-provider pins live in config.json under DREAM_STUDIO_HOME -- isolated to a
    per-test tmp dir so setting one cannot leak into this developer's real
    ~/.dream-studio or into another test in this session (conftest.py sets
    DREAM_STUDIO_HOME once, session-wide). Same approach
    test_seat_pin_installer_routing.py's isolated_ds_home fixture uses."""
    monkeypatch.setenv("DREAM_STUDIO_HOME", str(tmp_path / "ds-home"))


def test_lane_models_resolves_the_registrys_own_model_with_no_pin(isolated_seat_pin_home):
    """No behavior change for the common case: every real seat today declares `sonnet`
    uniformly (scripts/seat_lanes_data.py's DEFAULT_MODEL), and lane_models() must read
    exactly that, not a literal of its own."""
    assert ra.lane_models()[REAL_SEAT] == "sonnet"


def test_lane_models_resolves_a_pinned_model(isolated_seat_pin_home):
    from core.config import seat_providers

    seat_providers.set_seat_provider(REAL_SEAT, provider="claude_code", model="opus")
    assert ra.lane_models()[REAL_SEAT] == "opus"


def test_dispatch_records_the_pinned_model_on_the_seats_own_assignment(db, isolated_seat_pin_home):
    """The pin's effect on a LIVE dispatch, not just a compiled/installed file."""
    from core.config import seat_providers

    seat_providers.set_seat_provider(REAL_SEAT, provider="claude_code", model="opus")
    doc = _dispatch(db)
    [slot] = [a for a in doc["assignments"] if a["seat"] == REAL_SEAT]
    assert slot["model"] == "opus"


def test_dispatch_with_no_pin_records_the_registrys_model(db, isolated_seat_pin_home):
    doc = _dispatch(db)
    [slot] = [a for a in doc["assignments"] if a["seat"] == REAL_SEAT]
    assert slot["model"] == "sonnet"


def test_status_surfaces_the_seats_resolved_model(db, isolated_seat_pin_home):
    from core.config import seat_providers

    seat_providers.set_seat_provider(REAL_SEAT, provider="claude_code", model="opus")
    _dispatch(db)
    status = review_status(WO_ID, db_path=db)
    assert status["seat_models"][REAL_SEAT] == "opus"


def test_a_changed_pin_forces_a_new_round_at_the_same_commit(db, isolated_seat_pin_home):
    """The idempotency interaction this task is most likely to get subtly wrong: a pin
    changing between two dispatches of the SAME sha, with the SAME raw assignments, must
    still open a new round -- the resolved content (including the model) differs even
    though nothing the caller passed did."""
    from core.config import seat_providers

    first = _dispatch(db)
    assert first["round"] == 1
    assert "already_dispatched" not in first

    seat_providers.set_seat_provider(REAL_SEAT, provider="claude_code", model="opus")
    second = _dispatch(db)
    assert second["round"] == 2, "a pin change is a resolved-content change, not a no-op"
    assert "already_dispatched" not in second
    [slot] = [a for a in second["assignments"] if a["seat"] == REAL_SEAT]
    assert slot["model"] == "opus"


def test_an_unchanged_pin_stays_idempotent_across_two_dispatches(db, isolated_seat_pin_home):
    """The other half: a pin that is ALREADY standing, unchanged between two dispatches
    of the same commit, must not itself manufacture a spurious new round."""
    from core.config import seat_providers

    seat_providers.set_seat_provider(REAL_SEAT, provider="claude_code", model="opus")
    first = _dispatch(db)
    assert first["round"] == 1

    second = _dispatch(db)
    assert second["round"] == 1
    assert second["already_dispatched"] is True
    assert second["credentials"] == {}


# ── mission-domain-consequence is gated by client, not by changed paths ─────
#
# canonical/review_lanes.yml's mission-domain-consequence lane has no `scope:`, so
# core.gates.round_table.lane_is_relevant's path-based default ("absence means
# always-relevant") hands it to every single dispatch of every project. Its own cited
# precedents (platform#504, platform#673, fulcrum-gateway#53) are all Fulcrum-sourced, so
# apply_mission_lane_client_gate strips it from a dispatch whose project resolves to a
# client other than MISSION_REVIEW_CLIENTS, and leaves it alone when that client cannot be
# determined at all -- the fail-open direction `lane_is_relevant` itself already uses.

MISSION_SEAT = "The receiver's view"  # the real seat that owns MISSION_LANE_ID


def test_mission_review_clients_is_seeded_with_only_fulcrum():
    """Locks the seed set down: every one of the lane's own cited precedents in
    canonical/review_lanes.yml is Fulcrum-sourced, and nothing else is named. A second
    client belongs here only as a deliberate, reviewed edit -- this test fails loudly if
    one is ever added by accident alongside unrelated work."""
    assert MISSION_REVIEW_CLIENTS == frozenset({"fulcrum"})


def test_gate_leaves_assignments_unchanged_when_client_is_unknown():
    """client_id=None -- no work order, no project_path, or a resolution that genuinely
    failed -- must never strip the lane. This is the fail-open direction itself, isolated
    from every DB/dispatch concern."""
    slots = [{"reviewer": "r", "seat": MISSION_SEAT, "lanes": [MISSION_LANE_ID, "other-lane"]}]
    assert apply_mission_lane_client_gate(slots, None) == slots


def test_gate_leaves_assignments_unchanged_when_client_is_fulcrum():
    slots = [{"reviewer": "r", "seat": MISSION_SEAT, "lanes": [MISSION_LANE_ID, "other-lane"]}]
    assert apply_mission_lane_client_gate(slots, "fulcrum") == slots


def test_gate_strips_the_lane_when_client_is_known_and_not_fulcrum():
    slots = [{"reviewer": "r", "seat": MISSION_SEAT, "lanes": [MISSION_LANE_ID, "other-lane"]}]
    out = apply_mission_lane_client_gate(slots, "seayinsights")
    assert out == [{"reviewer": "r", "seat": MISSION_SEAT, "lanes": ["other-lane"]}]


def test_gate_strips_the_lane_for_the_default_client_too():
    """THE CASE THE GATE EXISTS FOR. `seayinsights` is the default every unattributed
    project lands on (core.clients.queries.DEFAULT_CLIENT_ID) -- an unrelated SaaS product
    or an open-source library resolves to exactly this value, not to None. Treating it as
    "unknown" here would leave the confirmed problem unfixed for the overwhelming majority
    of real projects, so this is distinct from the client=None fail-open test above."""
    slots = [{"reviewer": "r", "seat": MISSION_SEAT, "lanes": [MISSION_LANE_ID]}]
    assert apply_mission_lane_client_gate(slots, "seayinsights") == []


def test_gate_drops_a_slot_left_with_no_lanes():
    """A seat whose only selected lane was mission-domain-consequence must not dispatch a
    reviewer nothing left to review -- the slot itself disappears, not an empty `lanes`.
    Uses a different non-fulcrum client than the default-client test above, so this is a
    distinct case (any known, non-mission client drops an emptied slot) rather than a
    restatement of it."""
    slots = [{"reviewer": "r", "seat": MISSION_SEAT, "lanes": [MISSION_LANE_ID]}]
    assert apply_mission_lane_client_gate(slots, "hypershift") == []


def test_gate_keeps_a_slots_other_lanes_when_stripping_this_one():
    slots = [
        {"reviewer": "r1", "seat": MISSION_SEAT, "lanes": [MISSION_LANE_ID, "a", "b"]},
        {"reviewer": "r2", "seat": "Claim integrity", "lanes": ["c"]},
    ]
    out = apply_mission_lane_client_gate(slots, "seayinsights")
    assert out == [
        {"reviewer": "r1", "seat": MISSION_SEAT, "lanes": ["a", "b"]},
        {"reviewer": "r2", "seat": "Claim integrity", "lanes": ["c"]},
    ]


def test_client_id_for_work_order_reads_the_resolved_column(db):
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "UPDATE business_projects SET client_id = 'fulcrum' WHERE project_id = ?",
            (PROJECT_ID,),
        )
        conn.commit()
    finally:
        conn.close()
    assert ra._client_id_for_work_order(WO_ID, db_path=db) == "fulcrum"


def test_client_id_for_work_order_is_none_for_an_unknown_work_order(db):
    assert ra._client_id_for_work_order("wo-does-not-exist", db_path=db) is None


def test_client_id_for_work_order_is_none_when_the_column_is_null(db):
    """The `db` fixture's own project row never sets client_id -- it starts NULL, the
    realistic starting state for any project created before a review has ever resolved
    one."""
    assert ra._client_id_for_work_order(WO_ID, db_path=db) is None


def _set_client(db: Path, client_id: str) -> None:
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "UPDATE business_projects SET client_id = ? WHERE project_id = ?",
            (client_id, PROJECT_ID),
        )
        conn.commit()
    finally:
        conn.close()


def _mock_dispatch_plumbing(monkeypatch):
    from core.gates import lane_sandbox

    monkeypatch.setattr(lane_sandbox, "docker_available", _up)
    monkeypatch.setattr(lane_sandbox, "resolve_sha", lambda ref, *, repo_root: "a" * 40)
    monkeypatch.setattr(lane_sandbox, "build_image", lambda sha, *, repo_root: "ds-review:fake")


def _lanes_in(doc: dict) -> set:
    return {lane for slot in doc["assignments"] for lane in slot["lanes"]}


def test_dispatch_includes_the_mission_lane_when_the_resolved_client_is_fulcrum(
    db, monkeypatch, fake_committed_paths
):
    """No regression for the lane's actual intended audience: a Fulcrum project's review
    still asks the mission-consequence question."""
    _mock_dispatch_plumbing(monkeypatch)
    _set_client(db, "fulcrum")

    doc = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)

    assert MISSION_LANE_ID in _lanes_in(doc)


def test_dispatch_excludes_the_mission_lane_when_the_resolved_client_is_not_fulcrum(
    db, monkeypatch, fake_committed_paths
):
    """THE CONFIRMED PROBLEM, FIXED: a project resolved to any client other than Fulcrum
    -- here the SeayInsights default, the realistic case for an unrelated SaaS product or
    an open-source library -- no longer gets asked a CUI-classification question."""
    _mock_dispatch_plumbing(monkeypatch)
    _set_client(db, "seayinsights")

    doc = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)

    assert MISSION_LANE_ID not in _lanes_in(doc)


def test_dispatch_keeps_the_mission_lane_when_client_resolution_genuinely_fails(
    db, monkeypatch, fake_committed_paths
):
    """FAIL-OPEN, PROVEN END TO END, NOT ASSUMED. The project's client starts NULL (the
    `db` fixture's own default) and reconcile_project_client_from_review -- which would
    otherwise resolve and write one on this very dispatch -- is forced to fail, the same
    way a real resolution failure (an unreadable project_path, a broken git worktree)
    would leave nothing for `_client_id_for_work_order` to read. The lane must stay
    included, and nothing must get written to business_projects.client_id."""
    _mock_dispatch_plumbing(monkeypatch)

    import core.clients.backfill as client_backfill

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated resolution failure")

    monkeypatch.setattr(client_backfill, "reconcile_project_client_from_review", _boom)

    doc = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)

    assert MISSION_LANE_ID in _lanes_in(doc)
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT client_id FROM business_projects WHERE project_id = ?", (PROJECT_ID,)
        ).fetchone()
    finally:
        conn.close()
    assert row[0] is None, "a genuinely failed resolution must write nothing"


def test_a_changed_client_resolution_forces_a_new_round_at_the_same_commit(
    db, monkeypatch, fake_committed_paths
):
    """The idempotency interaction this gate is most likely to get subtly wrong, mirroring
    the model-pin test above (test_a_changed_pin_forces_a_new_round_at_the_same_commit) for
    a client-resolution change instead: the resolved client changing between two dispatches
    of the SAME sha, with nothing else different, must still open a new round -- the lane
    SET a seat is assigned now differs even though no caller-passed input changed."""
    _mock_dispatch_plumbing(monkeypatch)
    _set_client(db, "seayinsights")

    first = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)
    assert first["round"] == 1
    assert "already_dispatched" not in first
    assert MISSION_LANE_ID not in _lanes_in(first)

    _set_client(db, "fulcrum")

    second = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)
    assert second["round"] == 2, "a changed client resolution is a resolved-content change"
    assert "already_dispatched" not in second
    assert MISSION_LANE_ID in _lanes_in(second)


def test_an_unchanged_client_resolution_stays_idempotent_across_two_dispatches(
    db, monkeypatch, fake_committed_paths
):
    """The other half: a client that is already standing, unchanged between two dispatches
    of the same commit, must not itself manufacture a spurious new round."""
    _mock_dispatch_plumbing(monkeypatch)
    _set_client(db, "fulcrum")

    first = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)
    assert first["round"] == 1

    second = dispatch_review_round(WO_ID, repo_root=REPO_ROOT, db_path=db)
    assert second.get("already_dispatched") is True
    assert second["round"] == 1
